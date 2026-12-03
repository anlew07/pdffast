"""
识别页底辅助信息和边缘页脚。

结合字号、同栏连续性、对侧正文位置和图表区域，决定页底内容的相对顺序。
"""

from __future__ import annotations

from typing import Any

from .shared import (
    bbox_center,
    bbox_intersection_area,
    clean_text,
    finite_number,
    median_number,
    point_inside_bbox,
    raw_char_bbox,
)


# 页底辅助信息和页脚文字
#
# 解决多栏论文页常见问题：
# 左/右栏主正文之外，页底还存在作者信息、收稿信息、单位、版权声明等。
#
# 这里只使用几何 + 字号证据：
# - 不匹配任何具体期刊名、作者信息、版权文本或其他样本字符串；
# - ancillary 不删除，只移动到主正文之后；
# - 极底部、跨栏、明显小字号的 footer text 才从 logical flow 排除；
# - 保留页面快照和页面结构的原始证据。
# ----------------------------------------------------------------------
BOTTOM_FLOW_MAIN_REF_MAX_TOP_RATIO = 0.65
BOTTOM_ANCILLARY_MIN_TOP_RATIO = 0.66
BOTTOM_ANCILLARY_EXTREME_TOP_RATIO = 0.88
# strong：字号明显小于主正文。
# moderate：字号只略小，但必须同时满足“对侧正文继续 + 连续 run”。
BOTTOM_ANCILLARY_STRONG_FONT_RATIO = 0.88
BOTTOM_ANCILLARY_MODERATE_FONT_RATIO = 0.92

BOTTOM_ANCILLARY_MIN_ITEM_CHARS = 8

BOTTOM_ANCILLARY_STRONG_MIN_RUN_ITEMS = 2
BOTTOM_ANCILLARY_STRONG_MIN_RUN_CHARS = 80

BOTTOM_ANCILLARY_MODERATE_MIN_RUN_ITEMS = 3
BOTTOM_ANCILLARY_MODERATE_MIN_RUN_CHARS = 120

BOTTOM_ANCILLARY_OPPOSITE_CONTINUE_RATIO = 0.04

# 图 / 图表区域保护：
# 小字号如果实际落在 image/vector 的二维区域中，更可能是图内标签、坐标、图例，
# 不能因为“小字号 + 靠下”就当 ancillary。
BOTTOM_FLOW_FIGURE_PROTECT_MIN_TEXT_COVERAGE = 0.20
BOTTOM_FLOW_FIGURE_PROTECT_CENTER_INSIDE = True

# 已确认 ancillary run 的“向下连续扩展”。
#
# 用途：
# 某些页底辅助信息前半段满足“对侧正文继续”，后半段由于右栏正文已经接近页底，
# 不再满足该条件，但它仍然是同一段连续的小字号辅助信息。
#
# 扩展只允许：
# - 同一栏；
# - 位于已确认 ancillary run 的下方；
# - 与上一段距离较近；
# - 字号与 ancillary run 相近；
# - 字号仍明显小于该栏主正文；
# - 不落在 image/vector 区域。
#
# 不使用任何具体文字或样本特征。
BOTTOM_ANCILLARY_TAIL_MAX_GAP_RATIO = 0.07
BOTTOM_ANCILLARY_TAIL_FONT_TOLERANCE_RATIO = 0.10
BOTTOM_ANCILLARY_TAIL_MIN_TOP_RATIO = 0.66

# v0.2.9：
# PDF text block 的 bbox 可能彼此纵向重叠，因此不能要求
# next.top >= previous.bottom 才叫“向下连续”。
#
# 改为：
# - 候选 top 必须继续向下推进；
# - 若 bbox 重叠，则 effective_gap=0；
# - 若不重叠，再用真实 gap 控制断层；
# - 不允许同 top / 往回的 block 被 tail extension 吸收。
BOTTOM_ANCILLARY_TAIL_MIN_TOP_PROGRESS_RATIO = 0.001

BOUNDARY_FOOTER_TEXT_MIN_TOP_RATIO = 0.90
BOUNDARY_FOOTER_TEXT_MIN_BOTTOM_RATIO = 0.94
BOUNDARY_FOOTER_TEXT_MAX_HEIGHT_RATIO = 0.08
BOUNDARY_FOOTER_TEXT_MIN_WIDTH_RATIO = 0.50
BOUNDARY_FOOTER_TEXT_MAX_FONT_RATIO = 0.90
BOUNDARY_FOOTER_TEXT_MIN_CHARS = 8
BOUNDARY_FOOTER_COMPANION_Y_TOL_RATIO = 0.03


def char_inside_noise_region(
    char_bbox_value: dict[str, float],
    regions: list[dict[str, Any]],
) -> bool:
    center_x = (
        char_bbox_value["x0"]
        + char_bbox_value["x1"]
    ) / 2.0

    center_y = (
        char_bbox_value["top"]
        + char_bbox_value["bottom"]
    ) / 2.0

    for region in regions:
        bbox = region.get("bbox")

        if not isinstance(bbox, dict):
            continue

        if point_inside_bbox(
            center_x,
            center_y,
            bbox,
            tolerance=1.0,
        ):
            return True

    return False


def item_font_sizes(
    raw_page: dict[str, Any],
    item: dict[str, Any],
    ignored_noise_regions: list[dict[str, Any]] | None = None,
) -> list[float]:
    bbox = item.get("bbox")

    if not isinstance(bbox, dict):
        return []

    result: list[float] = []

    for char in raw_page.get(
        "chars",
        [],
    ):
        if not isinstance(char, dict):
            continue

        value = str(
            char.get("text", "")
        )

        if not value.strip():
            continue

        char_bbox_value = raw_char_bbox(
            char
        )

        if char_bbox_value is None:
            continue

        center_x = (
            char_bbox_value["x0"]
            + char_bbox_value["x1"]
        ) / 2.0

        center_y = (
            char_bbox_value["top"]
            + char_bbox_value["bottom"]
        ) / 2.0

        if not point_inside_bbox(
            center_x,
            center_y,
            bbox,
            tolerance=1.0,
        ):
            continue

        if (
            ignored_noise_regions
            and char_inside_noise_region(
                char_bbox_value,
                ignored_noise_regions,
            )
        ):
            continue

        size = char.get("size")

        if not finite_number(size):
            continue

        result.append(
            float(size)
        )

    return result


def item_font_stat(
    raw_page: dict[str, Any],
    item: dict[str, Any],
    ignored_noise_regions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    sizes = item_font_sizes(
        raw_page,
        item,
        ignored_noise_regions,
    )

    return {
        "median_font_size":
            (
                round(
                    median_number(sizes),
                    4,
                )
                if sizes
                else None
            ),
        "font_char_count":
            len(sizes),
        "_font_sizes":
            sizes,
    }


def vertical_center(
    bbox: dict[str, float],
) -> float:
    return (
        bbox["top"]
        + bbox["bottom"]
    ) / 2.0


def vertically_close(
    first: dict[str, float],
    second: dict[str, float],
    tolerance: float,
) -> bool:
    return abs(
        vertical_center(first)
        - vertical_center(second)
    ) <= tolerance


def bbox_area(
    bbox: dict[str, float],
) -> float:
    return max(
        0.0,
        bbox["x1"] - bbox["x0"],
    ) * max(
        0.0,
        bbox["bottom"] - bbox["top"],
    )


def point_in_bbox(
    x: float,
    y: float,
    bbox: dict[str, float],
    tolerance: float = 0.0,
) -> bool:
    return (
        bbox["x0"] - tolerance
        <= x
        <= bbox["x1"] + tolerance
        and bbox["top"] - tolerance
        <= y
        <= bbox["bottom"] + tolerance
    )


def item_is_inside_figure_region(
    item: dict[str, Any],
    items: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """
    保护图内文字。

    只使用页面结构已有的二维几何证据：
    - image
    - vector

    若 text item 的中心落在图区域内，
    或 text bbox 有足够比例被图区域覆盖，
    则它不能被 bottom ancillary 规则搬到正文之后。

    不使用任何具体文字、页码、期刊名或样本 block_id。
    """
    if (
        item["block"].get(
            "block_type"
        )
        != "text"
    ):
        return None

    text_bbox = item.get(
        "bbox"
    )

    if not isinstance(
        text_bbox,
        dict,
    ):
        return None

    text_area = bbox_area(
        text_bbox
    )

    center_x, center_y = bbox_center(
        text_bbox
    )

    for other in items:
        if other is item:
            continue

        other_type = other[
            "block"
        ].get(
            "block_type"
        )

        if other_type not in {
            "image",
            "vector",
        }:
            continue

        figure_bbox = other.get(
            "bbox"
        )

        if not isinstance(
            figure_bbox,
            dict,
        ):
            continue

        center_inside = (
            BOTTOM_FLOW_FIGURE_PROTECT_CENTER_INSIDE
            and point_in_bbox(
                center_x,
                center_y,
                figure_bbox,
                tolerance=1.0,
            )
        )

        overlap_area = (
            bbox_intersection_area(
                text_bbox,
                figure_bbox,
            )
        )

        coverage = (
            overlap_area
            / text_area
            if text_area > 0
            else 0.0
        )

        if (
            center_inside
            or coverage
            >= BOTTOM_FLOW_FIGURE_PROTECT_MIN_TEXT_COVERAGE
        ):
            return {
                "protected_by":
                    other[
                        "block"
                    ].get(
                        "block_id"
                    ),
                "protected_type":
                    other_type,
                "text_coverage":
                    round(
                        coverage,
                        4,
                    ),
                "center_inside":
                    center_inside,
            }

    return None


def classify_bottom_flows(
    page: dict[str, Any],
    raw_page: dict[str, Any],
    items: list[dict[str, Any]],
    ignored_noise_regions: list[dict[str, Any]] | None = None,
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    dict[str, Any],
]:
    """
    返回：
      active_items:
          仍参与 reading order 的 item（main + ancillary）

      ancillary_items:
          不删除，只在主正文之后输出

      footer_excluded:
          强证据确认的极底部 footer text，从 logical flow 排除

      diagnostics:
          字号参考与判定证据

    仅在多栏页调用。
    """
    try:
        page_width = float(
            page.get("width", 0.0)
            or 0.0
        )

        page_height = float(
            page.get("height", 0.0)
            or 0.0
        )
    except (
        TypeError,
        ValueError,
    ):
        return (
            items,
            [],
            [],
            {
                "status": "skipped",
                "reason": "invalid_page_size",
            },
        )

    if (
        page_width <= 0
        or page_height <= 0
    ):
        return (
            items,
            [],
            [],
            {
                "status": "skipped",
                "reason": "invalid_page_size",
            },
        )

    # --------------------------------------------------------------
    # 1. 给 text item 计算局部字号证据。
    # --------------------------------------------------------------
    for item in items:
        item.setdefault(
            "flow_role",
            "main",
        )

        if (
            item["block"].get(
                "block_type"
            )
            != "text"
        ):
            item[
                "median_font_size"
            ] = None
            item[
                "font_char_count"
            ] = 0
            continue

        stat = item_font_stat(
            raw_page,
            item,
            ignored_noise_regions,
        )

        item[
            "median_font_size"
        ] = stat[
            "median_font_size"
        ]

        item[
            "font_char_count"
        ] = stat[
            "font_char_count"
        ]

        item[
            "_font_sizes"
        ] = stat[
            "_font_sizes"
        ]

    # --------------------------------------------------------------
    # 2. 主栏字号参考。
    # 只使用页面前 65% 内的 left/right text，避免页底脚注反向污染参考。
    # --------------------------------------------------------------
    column_refs: dict[
        str,
        float | None,
    ] = {
        "left": None,
        "right": None,
    }

    for side in (
        "left",
        "right",
    ):
        pooled: list[float] = []

        for item in items:
            if (
                item.get("role") != side
                or item["block"].get(
                    "block_type"
                )
                != "text"
            ):
                continue

            bbox = item["bbox"]

            if (
                bbox["top"]
                / page_height
                >
                BOTTOM_FLOW_MAIN_REF_MAX_TOP_RATIO
            ):
                continue

            pooled.extend(
                item.get(
                    "_font_sizes",
                    [],
                )
            )

        column_refs[side] = (
            median_number(
                pooled
            )
        )

    valid_refs = [
        value
        for value in column_refs.values()
        if (
            value is not None
            and value > 0
        )
    ]

    global_ref = (
        median_number(
            valid_refs
        )
        if valid_refs
        else None
    )

    # 无可靠主文字号参考时，保守不做 bottom-flow 自动判定。
    if (
        global_ref is None
        or global_ref <= 0
    ):
        for item in items:
            item.pop(
                "_font_sizes",
                None,
            )

        return (
            items,
            [],
            [],
            {
                "status": "skipped",
                "reason": "no_reliable_main_font_reference",
                "column_font_reference":
                    column_refs,
            },
        )

    # --------------------------------------------------------------
    # 3. 先识别极底部跨栏 footer text seed。
    # --------------------------------------------------------------
    footer_seed_ids: set[
        str
    ] = set()

    for item in items:
        block = item["block"]

        if (
            block.get("block_type")
            != "text"
            or item.get("role")
            != "span"
        ):
            continue

        bbox = item["bbox"]

        width_ratio = (
            bbox["x1"]
            - bbox["x0"]
        ) / page_width

        height_ratio = (
            bbox["bottom"]
            - bbox["top"]
        ) / page_height

        top_ratio = (
            bbox["top"]
            / page_height
        )

        bottom_ratio = (
            bbox["bottom"]
            / page_height
        )

        font_size = item.get(
            "median_font_size"
        )

        char_count = int(
            item.get(
                "font_char_count",
                0,
            )
            or 0
        )

        if (
            font_size is None
            or char_count
            < BOUNDARY_FOOTER_TEXT_MIN_CHARS
        ):
            continue

        if (
            top_ratio
            >= BOUNDARY_FOOTER_TEXT_MIN_TOP_RATIO
            and bottom_ratio
            >= BOUNDARY_FOOTER_TEXT_MIN_BOTTOM_RATIO
            and height_ratio
            <= BOUNDARY_FOOTER_TEXT_MAX_HEIGHT_RATIO
            and width_ratio
            >= BOUNDARY_FOOTER_TEXT_MIN_WIDTH_RATIO
            and font_size
            <= global_ref
            * BOUNDARY_FOOTER_TEXT_MAX_FONT_RATIO
        ):
            block_id = str(
                block.get(
                    "block_id"
                )
            )

            footer_seed_ids.add(
                block_id
            )

    # --------------------------------------------------------------
    # 4. 同一极底部 band 的小字号 companion 一并视为 footer。
    #    例如页面结构把一条页脚拆成跨栏块和左右小块。
    # --------------------------------------------------------------
    footer_ids = set(
        footer_seed_ids
    )

    footer_seed_items = [
        item
        for item in items
        if str(
            item["block"].get(
                "block_id"
            )
        )
        in footer_seed_ids
    ]

    if footer_seed_items:
        y_tolerance = (
            page_height
            * BOUNDARY_FOOTER_COMPANION_Y_TOL_RATIO
        )

        for item in items:
            block = item["block"]
            block_id = str(
                block.get(
                    "block_id"
                )
            )

            if (
                block_id in footer_ids
                or block.get(
                    "block_type"
                )
                != "text"
            ):
                continue

            bbox = item["bbox"]

            if (
                bbox["top"]
                / page_height
                <
                BOUNDARY_FOOTER_TEXT_MIN_TOP_RATIO
            ):
                continue

            font_size = item.get(
                "median_font_size"
            )

            if (
                font_size is None
                or font_size
                >
                global_ref
                * BOUNDARY_FOOTER_TEXT_MAX_FONT_RATIO
            ):
                continue

            if any(
                vertically_close(
                    bbox,
                    seed["bbox"],
                    y_tolerance,
                )
                for seed
                in footer_seed_items
            ):
                footer_ids.add(
                    block_id
                )

    footer_excluded: list[
        dict[str, Any]
    ] = []

    remaining: list[
        dict[str, Any]
    ] = []

    for item in items:
        block_id = str(
            item["block"].get(
                "block_id"
            )
        )

        if block_id not in footer_ids:
            remaining.append(
                item
            )
            continue

        is_seed = (
            block_id
            in footer_seed_ids
        )

        footer_excluded.append(
            {
                "block_id":
                    item["block"].get(
                        "block_id"
                    ),
                "block_type":
                    item["block"].get(
                        "block_type"
                    ),
                "bbox":
                    item["bbox"],
                "text_preview":
                    clean_text(
                        item["block"].get(
                            "text"
                        )
                    )[:160]
                    or None,
                "reason":
                    (
                        "boundary_footer_text"
                        if is_seed
                        else
                        "boundary_footer_text_companion"
                    ),
                "classification":
                    "boundary_footer_text",
                "action":
                    "auto_remove_from_logical_flow",
                "candidate_ids":
                    [],
                "candidate_types": [
                    "boundary_footer_text"
                ],
                "matched_texts":
                    [],
                "evidence": {
                    "median_font_size":
                        item.get(
                            "median_font_size"
                        ),
                    "global_main_font_reference":
                        round(
                            global_ref,
                            4,
                        ),
                    "top_ratio":
                        round(
                            item["bbox"]["top"]
                            / page_height,
                            4,
                        ),
                    "bottom_ratio":
                        round(
                            item["bbox"]["bottom"]
                            / page_height,
                            4,
                        ),
                    "role":
                        item.get(
                            "role"
                        ),
                    "seed":
                        is_seed,
                },
                "original_index":
                    item.get(
                        "original_index"
                    ),
            }
        )

    # --------------------------------------------------------------
    # 5. 页底辅助信息
    # 小字号 + 页底区域。
    #
    # 主要证据：
    # A. 对侧主正文仍继续向下；或
    # B. 自己已经处于极底部区域。
    #
    # 单个短小元素不够；至少形成一个 run，防止把普通注释误判。
    # --------------------------------------------------------------
    ancillary_ids: set[
        str
    ] = set()

    ancillary_diagnostics: list[
        dict[str, Any]
    ] = []

    for side in (
        "left",
        "right",
    ):
        own_ref = (
            column_refs.get(side)
            or global_ref
        )

        other_side = (
            "right"
            if side == "left"
            else "left"
        )

        other_ref = (
            column_refs.get(
                other_side
            )
            or global_ref
        )

        candidates: list[
            dict[str, Any]
        ] = []

        for item in remaining:
            if (
                item.get("role") != side
                or item["block"].get(
                    "block_type"
                )
                != "text"
            ):
                continue

            bbox = item["bbox"]

            top_ratio = (
                bbox["top"]
                / page_height
            )

            font_size = item.get(
                "median_font_size"
            )

            char_count = int(
                item.get(
                    "font_char_count",
                    0,
                )
                or 0
            )

            if (
                top_ratio
                < BOTTOM_ANCILLARY_MIN_TOP_RATIO
                or font_size is None
                or char_count
                < BOTTOM_ANCILLARY_MIN_ITEM_CHARS
                or font_size
                > own_ref
                * BOTTOM_ANCILLARY_MODERATE_FONT_RATIO
            ):
                continue

            # 图 / 图表二维区域保护。
            # 典型用途：曲线坐标、图例、标注、图内参数等不能被误搬成 ancillary。
            figure_protection = (
                item_is_inside_figure_region(
                    item,
                    remaining,
                )
            )

            if (
                figure_protection
                is not None
            ):
                continue

            # 对侧是否仍有“正常主文字号”的正文向更低处延伸。
            opposite_continues = any(
                (
                    other.get(
                        "role"
                    )
                    == other_side
                    and other[
                        "block"
                    ].get(
                        "block_type"
                    )
                    == "text"
                    and other.get(
                        "median_font_size"
                    )
                    is not None
                    and other.get(
                        "median_font_size"
                    )
                    >= other_ref * 0.94
                    and other[
                        "bbox"
                    ]["bottom"]
                    >= (
                        bbox["top"]
                        + page_height
                        * BOTTOM_ANCILLARY_OPPOSITE_CONTINUE_RATIO
                    )
                )
                for other
                in remaining
            )

            extreme_bottom = (
                top_ratio
                >= BOTTOM_ANCILLARY_EXTREME_TOP_RATIO
            )

            if not (
                opposite_continues
                or extreme_bottom
            ):
                continue

            font_ratio = (
                font_size
                / own_ref
            )

            evidence_tier = (
                "strong"
                if font_ratio
                <= BOTTOM_ANCILLARY_STRONG_FONT_RATIO
                else "moderate"
            )

            # moderate 不能仅靠“靠近页底”成立；
            # 必须有对侧主正文继续这一条额外证据。
            if (
                evidence_tier
                == "moderate"
                and not opposite_continues
            ):
                continue

            candidates.append(
                {
                    "item": item,
                    "opposite_continues":
                        opposite_continues,
                    "extreme_bottom":
                        extreme_bottom,
                    "font_ratio":
                        font_ratio,
                    "evidence_tier":
                        evidence_tier,
                }
            )

        strong_candidates = [
            entry
            for entry in candidates
            if entry[
                "evidence_tier"
            ]
            == "strong"
        ]

        moderate_candidates = [
            entry
            for entry in candidates
            if entry[
                "evidence_tier"
            ]
            == "moderate"
        ]

        strong_chars = sum(
            int(
                entry[
                    "item"
                ].get(
                    "font_char_count",
                    0,
                )
                or 0
            )
            for entry
            in strong_candidates
        )

        moderate_chars = sum(
            int(
                entry[
                    "item"
                ].get(
                    "font_char_count",
                    0,
                )
                or 0
            )
            for entry
            in moderate_candidates
        )

        strong_run_confirmed = (
            len(
                strong_candidates
            )
            >= BOTTOM_ANCILLARY_STRONG_MIN_RUN_ITEMS
            or strong_chars
            >= BOTTOM_ANCILLARY_STRONG_MIN_RUN_CHARS
        )

        moderate_run_confirmed = (
            len(
                moderate_candidates
            )
            >= BOTTOM_ANCILLARY_MODERATE_MIN_RUN_ITEMS
            or moderate_chars
            >= BOTTOM_ANCILLARY_MODERATE_MIN_RUN_CHARS
        )

        # 若 strong 已形成连续辅助区，则 strong + moderate 可一起纳入。
        # 若只有 moderate，则必须自己形成更强的连续 run。
        if strong_run_confirmed:
            confirmed_candidates = list(
                candidates
            )
        elif moderate_run_confirmed:
            confirmed_candidates = list(
                moderate_candidates
            )
        else:
            confirmed_candidates = []

        if not confirmed_candidates:
            continue

        candidates = confirmed_candidates

        for entry in candidates:
            item = entry[
                "item"
            ]

            block_id = str(
                item["block"].get(
                    "block_id"
                )
            )

            ancillary_ids.add(
                block_id
            )

            item[
                "flow_role"
            ] = "ancillary"

            ancillary_diagnostics.append(
                {
                    "block_id":
                        item["block"].get(
                            "block_id"
                        ),
                    "source_block_id":
                        item.get(
                            "source_block_id"
                        ),
                    "logical_fragment":
                        item.get(
                            "logical_fragment"
                        ),
                    "column":
                        side,
                    "median_font_size":
                        item.get(
                            "median_font_size"
                        ),
                    "column_main_font_reference":
                        round(
                            own_ref,
                            4,
                        ),
                    "font_ratio":
                        round(
                            float(
                                item.get(
                                    "median_font_size"
                                )
                            )
                            / own_ref,
                            4,
                        ),
                    "evidence_tier":
                        entry.get(
                            "evidence_tier"
                        ),
                    "top_ratio":
                        round(
                            item["bbox"]["top"]
                            / page_height,
                            4,
                        ),
                    "opposite_main_continues":
                        entry[
                            "opposite_continues"
                        ],
                    "extreme_bottom":
                        entry[
                            "extreme_bottom"
                        ],
                }
            )

    # --------------------------------------------------------------
    # 6. 延伸已确认的辅助信息范围
    #
    # 已经确认 ancillary run 后，允许沿同一栏向下继续吸收“紧邻、同字号级别”
    # 的尾部文本。这里不再要求“对侧正文继续”，因为对侧正文可能刚好已经结束。
    #
    # 关键保护：
    # - 只从已确认 run 向下扩展，不会凭空创建 ancillary；
    # - 碰到字号恢复到主正文级别的 text 就停止；
    # - 间距过大就停止；
    # - image/vector 内文字不扩展；
    # - 只处理同一栏。
    # --------------------------------------------------------------
    for side in (
        "left",
        "right",
    ):
        side_confirmed = [
            item
            for item in remaining
            if (
                item.get(
                    "role"
                )
                == side
                and str(
                    item["block"].get(
                        "block_id"
                    )
                )
                in ancillary_ids
            )
        ]

        if not side_confirmed:
            continue

        own_ref = (
            column_refs.get(
                side
            )
            or global_ref
        )

        run_fonts = [
            float(
                item.get(
                    "median_font_size"
                )
            )
            for item in side_confirmed
            if (
                item.get(
                    "median_font_size"
                )
                is not None
                and float(
                    item.get(
                        "median_font_size"
                    )
                )
                > 0
            )
        ]

        run_font_ref = (
            median_number(
                run_fonts
            )
        )

        if (
            run_font_ref is None
            or run_font_ref <= 0
        ):
            continue

        current_bottom = max(
            float(
                item["bbox"]["bottom"]
            )
            for item in side_confirmed
        )

        # 逻辑向下锚点使用“已确认 ancillary 中最靠下的 top”，
        # 不再使用 max(bottom) 作为候选入口。
        #
        # 原因：页面结构中的 PDF 文本块可能具有较高的边界框，
        # 后续独立 block 的 top 可能落在前一个 block 的 bbox 内部。
        current_anchor_top = max(
            float(
                item["bbox"]["top"]
            )
            for item in side_confirmed
        )

        min_top_progress = (
            page_height
            * BOTTOM_ANCILLARY_TAIL_MIN_TOP_PROGRESS_RATIO
        )

        tail_candidates = sorted(
            [
                item
                for item in remaining
                if (
                    item.get(
                        "role"
                    )
                    == side
                    and item[
                        "block"
                    ].get(
                        "block_type"
                    )
                    == "text"
                    and str(
                        item[
                            "block"
                        ].get(
                            "block_id"
                        )
                    )
                    not in ancillary_ids
                    and float(
                        item[
                            "bbox"
                        ]["top"]
                    )
                    > (
                        current_anchor_top
                        + min_top_progress
                    )
                )
            ],
            key=lambda item: (
                float(
                    item["bbox"]["top"]
                ),
                float(
                    item["bbox"]["x0"]
                ),
            ),
        )

        for item in tail_candidates:
            bbox = item[
                "bbox"
            ]

            candidate_top = float(
                bbox["top"]
            )

            top_progress = (
                candidate_top
                - current_anchor_top
            )

            if (
                top_progress
                <= min_top_progress
            ):
                continue

            # 考虑边界框重叠的间距
            # 若候选 top 仍位于当前 ancillary 纵向覆盖范围内，
            # 说明 bbox 有重叠，但逻辑起点已经继续向下，此时 gap=0。
            overlaps_confirmed_bbox = (
                candidate_top
                < current_bottom
            )

            gap = (
                0.0
                if overlaps_confirmed_bbox
                else (
                    candidate_top
                    - current_bottom
                )
            )

            # 只有真正存在明显空白断层时才停止扩展。
            if (
                gap
                > page_height
                * BOTTOM_ANCILLARY_TAIL_MAX_GAP_RATIO
            ):
                break

            top_ratio = (
                float(
                    bbox["top"]
                )
                / page_height
            )

            if (
                top_ratio
                < BOTTOM_ANCILLARY_TAIL_MIN_TOP_RATIO
            ):
                break

            font_size = item.get(
                "median_font_size"
            )

            char_count = int(
                item.get(
                    "font_char_count",
                    0,
                )
                or 0
            )

            # 遇到无法证明仍属于小字号辅助区的 text 就停止，
            # 不跨越它继续寻找后面的候选。
            if (
                font_size is None
                or char_count
                < BOTTOM_ANCILLARY_MIN_ITEM_CHARS
            ):
                break

            font_size = float(
                font_size
            )

            font_delta_ratio = abs(
                font_size
                - run_font_ref
            ) / run_font_ref

            still_small_vs_main = (
                font_size
                <= own_ref
                * BOTTOM_ANCILLARY_MODERATE_FONT_RATIO
            )

            similar_to_run = (
                font_delta_ratio
                <= BOTTOM_ANCILLARY_TAIL_FONT_TOLERANCE_RATIO
            )

            if not (
                still_small_vs_main
                and similar_to_run
            ):
                break

            figure_protection = (
                item_is_inside_figure_region(
                    item,
                    remaining,
                )
            )

            if (
                figure_protection
                is not None
            ):
                break

            block_id = str(
                item["block"].get(
                    "block_id"
                )
            )

            ancillary_ids.add(
                block_id
            )

            item[
                "flow_role"
            ] = "ancillary"

            ancillary_diagnostics.append(
                {
                    "block_id":
                        item["block"].get(
                            "block_id"
                        ),
                    "source_block_id":
                        item.get(
                            "source_block_id"
                        ),
                    "logical_fragment":
                        item.get(
                            "logical_fragment"
                        ),
                    "column":
                        side,
                    "median_font_size":
                        item.get(
                            "median_font_size"
                        ),
                    "column_main_font_reference":
                        round(
                            own_ref,
                            4,
                        ),
                    "font_ratio":
                        round(
                            font_size
                            / own_ref,
                            4,
                        ),
                    "evidence_tier":
                        "tail_extension",
                    "top_ratio":
                        round(
                            top_ratio,
                            4,
                        ),
                    "opposite_main_continues":
                        False,
                    "extreme_bottom":
                        (
                            top_ratio
                            >= BOTTOM_ANCILLARY_EXTREME_TOP_RATIO
                        ),
                    "tail_gap_ratio":
                        round(
                            gap
                            / page_height,
                            4,
                        ),
                    "tail_top_progress_ratio":
                        round(
                            top_progress
                            / page_height,
                            4,
                        ),
                    "tail_bbox_overlap":
                        overlaps_confirmed_bbox,
                    "tail_font_delta_ratio":
                        round(
                            font_delta_ratio,
                            4,
                        ),
                }
            )

            current_bottom = max(
                current_bottom,
                float(
                    bbox["bottom"]
                ),
            )

            current_anchor_top = max(
                current_anchor_top,
                candidate_top,
            )

            # 扩展后的新 item 也成为 run 的一部分，
            # 让连续多段尾部信息可以链式向下吸收。
            run_fonts.append(
                font_size
            )

            updated_run_font_ref = (
                median_number(
                    run_fonts
                )
            )

            if (
                updated_run_font_ref
                is not None
                and updated_run_font_ref
                > 0
            ):
                run_font_ref = (
                    updated_run_font_ref
                )

    ancillary_items = [
        item
        for item in remaining
        if str(
            item["block"].get(
                "block_id"
            )
        )
        in ancillary_ids
    ]

    active_items = list(
        remaining
    )

    # 临时字号数组不写入最终 JSON。
    for item in items:
        item.pop(
            "_font_sizes",
            None,
        )

    return (
        active_items,
        ancillary_items,
        footer_excluded,
        {
            "status": "completed",
            "column_font_reference": {
                side: (
                    round(
                        value,
                        4,
                    )
                    if value is not None
                    else None
                )
                for side, value
                in column_refs.items()
            },
            "global_main_font_reference":
                round(
                    global_ref,
                    4,
                ),
            "ancillary_count":
                len(
                    ancillary_items
                ),
            "footer_text_excluded_count":
                len(
                    footer_excluded
                ),
            "ancillary_items":
                ancillary_diagnostics,
        },
    )
