"""
按页面结构恢复块的阅读顺序。

分栏处理中使用词的几何证据识别误粘连块以及页脚噪声。
复杂页面保留风险标记，供后续质量检查处理。
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from .bottom_flows import classify_bottom_flows
from .shared import (
    PIPELINE_VERSION,
    READING_ORDER_VERSION,
    bbox_intersection_area,
    bbox_union,
    clean_text,
    group_words_into_lines,
    normalize_bbox,
    point_inside_bbox,
)


# 多栏页中，足够宽的 block 视为跨栏 block。
READING_SPAN_MIN_WIDTH_RATIO = 0.58

# bbox 跨过页面中线，且本身已有一定宽度时，
# 也视为跨栏 block。
READING_CROSS_MID_MIN_WIDTH_RATIO = 0.34

# 判断 block 与跨栏 separator 是否发生明显纵向重叠。
READING_VERTICAL_OVERLAP_TOLERANCE = 2.0

# 宽 text block 的“中缝证据”。
# 只检查页面结构中的宽文本块：
# 如果多行都呈现“左边一簇 + 右边一簇，中间没有单词跨过页面中线”，
# 据此区分误合成一个块的双栏正文和跨栏标题。
READING_WORD_BLOCK_TOLERANCE = 2.0
READING_GUTTER_LINE_Y_TOLERANCE = 5.0
READING_GUTTER_MIN_ABS = 8.0
READING_GUTTER_MIN_RATIO = 0.012
READING_GUTTER_MIN_EVIDENCE_LINES = 2
READING_GUTTER_MIN_EVIDENCE_RATIO = 0.50

# 只有 1 条 bilateral line 时，要求更强中缝证据。
# 用于拆开页面结构中误合到同一宽文本块的左右栏尾句。
READING_SINGLE_LINE_GUTTER_MIN_ABS = 10.0
READING_SINGLE_LINE_GUTTER_MIN_RATIO = 0.016
READING_SINGLE_LINE_MIN_TEXT_CHARS_PER_SIDE = 8

# 若当前 block 内确实存在已识别 watermark 干扰，
# 单行 gutter 对“较短一侧”的最小字符数可保守降低。
READING_NOISE_ASSISTED_SINGLE_LINE_MIN_CHARS_PER_SIDE = 4

# noise-inflated span 降回单侧时，
# 过滤水印后该侧至少要有这么多正文字符。
READING_NOISE_INFLATED_MIN_TEXT_CHARS = 8

# ----------------------------------------------------------------------
# 页面底边的表格式页脚
#
# 目标：
# 某些 PDF 的页脚本身由线框/单元格排版，页面快照和页面结构可能将其识别为表格。
# 仅在“极底部 + 很薄 + 几乎整页宽 + 原始几何越过底边 + 极少行”
# 这些强证据同时成立时，才把它从逻辑 reading order 排除。
#
# 注意：
# - 不匹配任何具体文字；
# - 不按固定页码判断；
# - 保留页面快照和页面结构的原始证据；
# - 保留页面结构标记的跨页表格候选。
# ----------------------------------------------------------------------
BOUNDARY_FOOTER_TOP_MIN_RATIO = 0.90
BOUNDARY_FOOTER_MAX_HEIGHT_RATIO = 0.10
BOUNDARY_FOOTER_MIN_WIDTH_RATIO = 0.90
BOUNDARY_FOOTER_STRONG_WIDTH_RATIO = 0.98
BOUNDARY_FOOTER_MIN_BOTTOM_OVERFLOW = 1.0
BOUNDARY_FOOTER_MAX_ROWS = 2
BOUNDARY_FOOTER_HORIZONTAL_OVERFLOW_TOL = 1.0


# 阅读顺序只记录结构块的次序，保留原始块数据。


def structure_blocks(
    page: dict[str, Any],
) -> list[dict[str, Any]]:
    blocks = page.get(
        "blocks",
        [],
    )

    if not isinstance(blocks, list):
        return []

    return [
        block
        for block in blocks
        if isinstance(block, dict)
    ]


def block_bbox(
    block: dict[str, Any],
) -> dict[str, float] | None:
    return normalize_bbox(
        block.get("bbox")
    )


def block_center_x(
    bbox: dict[str, float],
) -> float:
    return (
        bbox["x0"]
        + bbox["x1"]
    ) / 2.0


def block_center_y(
    bbox: dict[str, float],
) -> float:
    return (
        bbox["top"]
        + bbox["bottom"]
    ) / 2.0


def reading_column_role(
    block: dict[str, Any],
    bbox: dict[str, float],
    page_width: float,
    multi_column: bool,
) -> str:
    """
    只做几何角色判断：

    single:
      单栏页。

    left / right:
      多栏页中的左栏 / 右栏。

    span:
      明显跨栏的标题、表格、图片等。
    """
    if not multi_column:
        return "single"

    if page_width <= 0:
        return "unknown"

    width = (
        bbox["x1"]
        - bbox["x0"]
    )

    width_ratio = (
        width
        / page_width
    )

    mid = (
        page_width
        / 2.0
    )

    crosses_mid = (
        bbox["x0"]
        < mid
        < bbox["x1"]
    )

    if (
        width_ratio
        >= READING_SPAN_MIN_WIDTH_RATIO
    ):
        return "span"

    if (
        crosses_mid
        and width_ratio
        >= READING_CROSS_MID_MIN_WIDTH_RATIO
    ):
        return "span"

    # 页面结构为文本块提供 column 字段，
    # 优先复用，不重复发明另一套列判断。
    if (
        block.get("block_type")
        == "text"
    ):
        existing = str(
            block.get(
                "column",
                "",
            )
        )

        if existing in {
            "left",
            "right",
        }:
            return existing

    return (
        "left"
        if block_center_x(bbox) < mid
        else "right"
    )


def vertical_overlap(
    first: dict[str, float],
    second: dict[str, float],
) -> float:
    return max(
        0.0,
        min(
            first["bottom"],
            second["bottom"],
        )
        -
        max(
            first["top"],
            second["top"],
        ),
    )


def base_spatial_key(
    item: dict[str, Any],
) -> tuple[float, float, int, str]:
    bbox = item["bbox"]

    type_priority = {
        "text": 0,
        "table": 1,
        "image": 2,
        "vector": 3,
    }

    return (
        bbox["top"],
        bbox["x0"],
        type_priority.get(
            str(
                item["block"].get(
                    "block_type",
                    "",
                )
            ),
            99,
        ),
        str(
            item["block"].get(
                "block_id",
                "",
            )
        ),
    )


def column_key(
    item: dict[str, Any],
) -> tuple[float, float, int, int, str]:
    bbox = item["bbox"]

    return (
        bbox["top"],
        bbox["x0"],
        int(
            item.get(
                "original_index",
                0,
            )
        ),
        int(
            item.get(
                "fragment_rank",
                0,
            )
        ),
        str(
            item["block"].get(
                "block_id",
                "",
            )
        ),
    )


def build_reading_noise_regions(
    noise_result: dict[str, Any],
) -> dict[int, list[dict[str, Any]]]:
    """
    只使用标记为 auto_remove 的水印边界框。

    保留页面快照和页面结构的原始证据；
    只是告诉 reading-order gutter detector：
    这些 word 若落在水印 bbox 内，不应参与“是否跨页面中线”的判断。
    """
    regions: dict[
        int,
        list[dict[str, Any]],
    ] = defaultdict(list)

    for candidate in noise_result.get(
        "noise_candidates",
        [],
    ):
        if not isinstance(candidate, dict):
            continue

        if (
            candidate.get("type") != "watermark"
            or candidate.get("action") != "auto_remove"
        ):
            continue

        for occurrence in candidate.get(
            "occurrences",
            [],
        ):
            if not isinstance(occurrence, dict):
                continue

            page_number = occurrence.get(
                "page_number"
            )
            bbox = normalize_bbox(
                occurrence.get("bbox")
            )

            if (
                not isinstance(page_number, int)
                or bbox is None
            ):
                continue

            regions[
                page_number
            ].append(
                {
                    "bbox": bbox,
                    "candidate_id":
                        candidate.get(
                            "candidate_id"
                        ),
                    "text":
                        occurrence.get(
                            "text",
                            candidate.get(
                                "text"
                            ),
                        ),
                    "fontname":
                        occurrence.get(
                            "fontname"
                        ),
                    "font_size":
                        occurrence.get(
                            "font_size"
                        ),
                    "rotation_strength":
                        occurrence.get(
                            "rotation_strength"
                        ),
                }
            )

    return dict(regions)


def word_matches_ignored_noise(
    word: dict[str, Any],
    regions: list[dict[str, Any]],
) -> bool:
    word_bbox = word["bbox"]

    center_x = (
        word_bbox["x0"]
        + word_bbox["x1"]
    ) / 2.0

    center_y = (
        word_bbox["top"]
        + word_bbox["bottom"]
    ) / 2.0

    word_text = clean_text(
        word.get("text")
    )

    for region in regions:
        bbox = region.get(
            "bbox"
        )

        if not isinstance(
            bbox,
            dict,
        ):
            continue

        # 普通独立 watermark word。
        if point_inside_bbox(
            center_x,
            center_y,
            bbox,
            tolerance=1.0,
        ):
            return True

        # pdfplumber 有时会把旋转水印字符粘进正常 word，
        # 例如 "applications式due"。
        # 这里只影响 gutter 分类，不删除原始 word。
        noise_text = clean_text(
            region.get("text")
        )

        if (
            noise_text
            and noise_text in word_text
            and bbox_intersection_area(
                word_bbox,
                bbox,
            ) > 0
        ):
            return True

    return False


def raw_word_items(
    raw_page: dict[str, Any],
) -> list[dict[str, Any]]:
    """
    页面快照中原始词的轻量视图。

    v0.6.7 开始显式保留 source_word_index。
    页面结构和文本流用这个稳定的页内下标记录词的归属，
    不再只依赖 bbox 重新猜 raw word 属于哪个 text block。
    """
    result: list[dict[str, Any]] = []

    for word_index, word in enumerate(
        raw_page.get(
            "words",
            [],
        )
    ):
        if not isinstance(word, dict):
            continue

        bbox = normalize_bbox(word)
        value = clean_text(
            word.get("text")
        )

        if bbox is None or not value:
            continue

        result.append(
            {
                "text": value,
                "bbox": bbox,
                "source_word_index": word_index,
            }
        )

    return result


def words_inside_block(
    raw_page: dict[str, Any],
    bbox: dict[str, float],
    ignored_noise_regions: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []

    for word in raw_word_items(
        raw_page
    ):
        word_bbox = word["bbox"]

        center_x = (
            word_bbox["x0"]
            + word_bbox["x1"]
        ) / 2.0

        center_y = (
            word_bbox["top"]
            + word_bbox["bottom"]
        ) / 2.0

        if not point_inside_bbox(
            center_x,
            center_y,
            bbox,
            READING_WORD_BLOCK_TOLERANCE,
        ):
            continue

        if (
            ignored_noise_regions
            and word_matches_ignored_noise(
                word,
                ignored_noise_regions,
            )
        ):
            continue

        result.append(word)

    return result


def words_to_fragment_text(
    words: list[dict[str, Any]],
) -> str:
    lines = group_words_into_lines(
        words
    )

    rendered: list[str] = []

    for line in lines:
        ordered = sorted(
            line,
            key=lambda item:
                item["bbox"]["x0"],
        )

        value = clean_text(
            " ".join(
                item["text"]
                for item in ordered
            )
        )

        if value:
            rendered.append(
                value
            )

    return "\n".join(
        rendered
    )


def group_words_into_gutter_lines(
    words: list[dict[str, Any]],
) -> list[list[dict[str, Any]]]:
    words = sorted(
        words,
        key=lambda item: (
            item["bbox"]["top"],
            item["bbox"]["x0"],
        ),
    )

    lines: list[
        list[dict[str, Any]]
    ] = []

    for word in words:
        center_y = (
            word["bbox"]["top"]
            + word["bbox"]["bottom"]
        ) / 2.0

        if not lines:
            lines.append([word])
            continue

        current = lines[-1]

        current_center = sum(
            (
                item["bbox"]["top"]
                + item["bbox"]["bottom"]
            ) / 2.0
            for item in current
        ) / len(current)

        if (
            abs(
                center_y
                - current_center
            )
            <= READING_GUTTER_LINE_Y_TOLERANCE
        ):
            current.append(word)
        else:
            lines.append([word])

    return lines


def classify_wide_text_block(
    raw_page: dict[str, Any],
    block_bbox_value: dict[str, float],
    page_width: float,
    ignored_noise_regions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    区分：

    true_span:
        真正跨栏标题 / 作者行等。
        常见特征：单词会自然穿过页面中线，或者中线附近没有稳定中缝。

    merged_two_column:
        页面结构把同一高度的左右栏正文合成一个宽文本块。
        常见特征：多行同时在左右两侧有词，但没有任何单词跨过中线，
        且左右两簇之间存在稳定的页面中缝。

    insufficient:
        证据不足，保持原 span，不强拆。
    """
    if page_width <= 0:
        return {
            "classification": "insufficient",
            "reason": "invalid_page_width",
            "word_count": 0,
            "bilateral_line_count": 0,
            "gutter_evidence_line_count": 0,
            "gutter_evidence_ratio": 0.0,
        }

    original_words = words_inside_block(
        raw_page,
        block_bbox_value,
        None,
    )

    words = words_inside_block(
        raw_page,
        block_bbox_value,
        ignored_noise_regions,
    )

    ignored_noise_word_count = max(
        0,
        len(original_words) - len(words),
    )

    if not words:
        return {
            "classification": "insufficient",
            "reason": "no_stage1_words_after_noise_filter",
            "word_count": 0,
            "original_word_count": len(original_words),
            "ignored_noise_word_count": ignored_noise_word_count,
            "bilateral_line_count": 0,
            "gutter_evidence_line_count": 0,
            "gutter_evidence_ratio": 0.0,
            "_words": [],
            "_original_words": original_words,
        }

    mid = page_width / 2.0

    filtered_left_words = [
        item
        for item in words
        if (
            item["bbox"]["x0"]
            + item["bbox"]["x1"]
        ) / 2.0 < mid
    ]

    filtered_right_words = [
        item
        for item in words
        if (
            item["bbox"]["x0"]
            + item["bbox"]["x1"]
        ) / 2.0 >= mid
    ]

    filtered_left_chars = len(
        clean_text(
            " ".join(
                item["text"]
                for item in filtered_left_words
            )
        )
    )

    filtered_right_chars = len(
        clean_text(
            " ".join(
                item["text"]
                for item in filtered_right_words
            )
        )
    )

    # 典型场景：
    # 页面结构中的块被旋转水印的边界框拉宽成跨栏块，
    # 去掉 watermark 对 gutter 的影响后，正文实际上只落在一侧。
    noise_inflated_side = None

    if ignored_noise_word_count > 0:
        if (
            filtered_left_words
            and not filtered_right_words
            and filtered_left_chars
            >= READING_NOISE_INFLATED_MIN_TEXT_CHARS
        ):
            noise_inflated_side = "left"

        elif (
            filtered_right_words
            and not filtered_left_words
            and filtered_right_chars
            >= READING_NOISE_INFLATED_MIN_TEXT_CHARS
        ):
            noise_inflated_side = "right"

    min_gutter = max(
        READING_GUTTER_MIN_ABS,
        page_width
        * READING_GUTTER_MIN_RATIO,
    )

    bilateral_lines = 0
    gutter_lines = 0
    crossing_lines = 0
    gutter_values: list[float] = []

    line_diagnostics: list[
        dict[str, Any]
    ] = []

    for line in group_words_into_gutter_lines(
        words
    ):
        ordered = sorted(
            line,
            key=lambda item:
                item["bbox"]["x0"],
        )

        left = [
            item
            for item in ordered
            if (
                item["bbox"]["x0"]
                + item["bbox"]["x1"]
            ) / 2.0 < mid
        ]

        right = [
            item
            for item in ordered
            if (
                item["bbox"]["x0"]
                + item["bbox"]["x1"]
            ) / 2.0 >= mid
        ]

        if not left or not right:
            continue

        bilateral_lines += 1

        crossing = [
            item
            for item in ordered
            if (
                item["bbox"]["x0"]
                < mid
                < item["bbox"]["x1"]
            )
        ]

        left_end = max(
            item["bbox"]["x1"]
            for item in left
        )

        right_start = min(
            item["bbox"]["x0"]
            for item in right
        )

        gap = (
            right_start
            - left_end
        )

        if crossing:
            crossing_lines += 1

        is_gutter = (
            not crossing
            and gap >= min_gutter
        )

        if is_gutter:
            gutter_lines += 1
            gutter_values.append(
                gap
            )

        line_diagnostics.append(
            {
                "top":
                    round(
                        min(
                            item["bbox"]["top"]
                            for item in ordered
                        ),
                        3,
                    ),
                "gap":
                    round(
                        gap,
                        3,
                    ),
                "crossing_word_count":
                    len(crossing),
                "gutter_evidence":
                    is_gutter,
            }
        )

    evidence_ratio = (
        gutter_lines
        / bilateral_lines
        if bilateral_lines > 0
        else 0.0
    )

    if noise_inflated_side is not None:
        return {
            "classification":
                f"noise_inflated_{noise_inflated_side}",
            "reason":
                "watermark_inflated_span_bbox_but_filtered_text_is_single_column",
            "word_count":
                len(words),
            "original_word_count":
                len(original_words),
            "ignored_noise_word_count":
                ignored_noise_word_count,
            "filtered_left_word_count":
                len(filtered_left_words),
            "filtered_right_word_count":
                len(filtered_right_words),
            "filtered_left_chars":
                filtered_left_chars,
            "filtered_right_chars":
                filtered_right_chars,
            "bilateral_line_count":
                bilateral_lines,
            "gutter_evidence_line_count":
                gutter_lines,
            "crossing_line_count":
                crossing_lines,
            "gutter_evidence_ratio":
                round(
                    evidence_ratio,
                    4,
                ),
            "line_diagnostics":
                line_diagnostics,
            "_words":
                words,
            "_original_words":
                original_words,
        }

    strong_single_line = False
    strong_single_line_gap = None
    strong_single_line_left_chars = 0
    strong_single_line_right_chars = 0

    if (
        bilateral_lines == 1
        and gutter_lines == 1
        and crossing_lines == 0
    ):
        diagnostic = next(
            (
                item
                for item in line_diagnostics
                if item.get(
                    "gutter_evidence"
                )
            ),
            None,
        )

        if diagnostic is not None:
            strong_single_line_gap = float(
                diagnostic.get(
                    "gap",
                    0.0,
                )
                or 0.0
            )

        ordered_words = sorted(
            words,
            key=lambda item: (
                item["bbox"]["top"],
                item["bbox"]["x0"],
            ),
        )

        left_text = " ".join(
            item["text"]
            for item in ordered_words
            if (
                item["bbox"]["x0"]
                + item["bbox"]["x1"]
            ) / 2.0 < mid
        )

        right_text = " ".join(
            item["text"]
            for item in ordered_words
            if (
                item["bbox"]["x0"]
                + item["bbox"]["x1"]
            ) / 2.0 >= mid
        )

        strong_single_line_left_chars = len(
            clean_text(left_text)
        )
        strong_single_line_right_chars = len(
            clean_text(right_text)
        )

        single_line_min_gutter = max(
            READING_SINGLE_LINE_GUTTER_MIN_ABS,
            page_width
            * READING_SINGLE_LINE_GUTTER_MIN_RATIO,
        )

        single_line_min_chars = (
            READING_NOISE_ASSISTED_SINGLE_LINE_MIN_CHARS_PER_SIDE
            if ignored_noise_word_count > 0
            else READING_SINGLE_LINE_MIN_TEXT_CHARS_PER_SIDE
        )

        strong_single_line = (
            strong_single_line_gap
            is not None
            and strong_single_line_gap
            >= single_line_min_gutter
            and strong_single_line_left_chars
            >= single_line_min_chars
            and strong_single_line_right_chars
            >= single_line_min_chars
        )

    if (
        gutter_lines
        >= READING_GUTTER_MIN_EVIDENCE_LINES
        and evidence_ratio
        >= READING_GUTTER_MIN_EVIDENCE_RATIO
    ):
        classification = (
            "merged_two_column"
        )
        reason = (
            "multiple_lines_show_left_right_clusters_with_center_gutter"
        )

    elif strong_single_line:
        classification = (
            "merged_two_column"
        )
        reason = (
            "strong_single_line_center_gutter"
        )

    elif (
        bilateral_lines > 0
        and crossing_lines > 0
    ):
        classification = (
            "true_span"
        )
        reason = (
            "words_naturally_cross_page_midline"
        )

    else:
        classification = (
            "insufficient"
        )
        reason = (
            "not_enough_center_gutter_evidence"
        )

    return {
        "classification":
            classification,
        "reason":
            reason,
        "word_count":
            len(words),
        "original_word_count":
            len(original_words),
        "ignored_noise_word_count":
            ignored_noise_word_count,
        "filtered_left_word_count":
            len(filtered_left_words),
        "filtered_right_word_count":
            len(filtered_right_words),
        "filtered_left_chars":
            filtered_left_chars,
        "filtered_right_chars":
            filtered_right_chars,
        "bilateral_line_count":
            bilateral_lines,
        "gutter_evidence_line_count":
            gutter_lines,
        "crossing_line_count":
            crossing_lines,
        "gutter_evidence_ratio":
            round(
                evidence_ratio,
                4,
            ),
        "min_required_gutter":
            round(
                min_gutter,
                3,
            ),
        "median_gutter":
            (
                round(
                    sorted(
                        gutter_values
                    )[
                        len(gutter_values)
                        // 2
                    ],
                    3,
                )
                if gutter_values
                else None
            ),
        "strong_single_line":
            strong_single_line,
        "strong_single_line_gap":
            (
                round(
                    strong_single_line_gap,
                    3,
                )
                if strong_single_line_gap
                is not None
                else None
            ),
        "strong_single_line_left_chars":
            strong_single_line_left_chars,
        "strong_single_line_right_chars":
            strong_single_line_right_chars,
        "line_diagnostics":
            line_diagnostics,
        "_words":
            words,
        "_original_words":
            original_words,
    }


def build_logical_text_fragment(
    source_block: dict[str, Any],
    words: list[dict[str, Any]],
    side: str,
) -> dict[str, Any] | None:
    if not words:
        return None

    bbox = bbox_union(
        [
            item["bbox"]
            for item in words
        ]
    )

    if bbox is None:
        return None

    source_block_id = str(
        source_block.get(
            "block_id",
            "unknown",
        )
    )

    suffix = (
        "L"
        if side == "left"
        else "R"
    )

    fragment = dict(
        source_block
    )

    fragment["block_id"] = (
        f"{source_block_id}__{suffix}"
    )
    fragment["source_block_id"] = (
        source_block_id
    )
    fragment["logical_fragment"] = (
        side
    )
    fragment["fragment_only"] = True
    fragment["column"] = side
    fragment["bbox"] = bbox
    fragment["text"] = (
        words_to_fragment_text(
            words
        )
    )
    fragment["source_word_indices"] = [
        int(item["source_word_index"])
        for item in words
        if isinstance(
            item.get("source_word_index"),
            int,
        )
    ]

    return fragment


def split_merged_two_column_block(
    block: dict[str, Any],
    evidence: dict[str, Any],
    page_width: float,
) -> tuple[
    list[dict[str, Any]],
    dict[str, Any] | None,
]:
    # 分类阶段允许过滤 watermark word；
    # 但 片段文本必须取自页面快照的原始词，避免把
    # "applications式due" 这类混合 word 整体丢掉。
    words = evidence.get(
        "_original_words",
        [],
    )

    if (
        not isinstance(words, list)
        or not words
        or page_width <= 0
    ):
        return [], None

    mid = page_width / 2.0

    left_words: list[
        dict[str, Any]
    ] = []

    right_words: list[
        dict[str, Any]
    ] = []

    for word in words:
        bbox = word["bbox"]

        center_x = (
            bbox["x0"]
            + bbox["x1"]
        ) / 2.0

        if center_x < mid:
            left_words.append(
                word
            )
        else:
            right_words.append(
                word
            )

    left_fragment = (
        build_logical_text_fragment(
            block,
            left_words,
            "left",
        )
    )

    right_fragment = (
        build_logical_text_fragment(
            block,
            right_words,
            "right",
        )
    )

    if (
        left_fragment is None
        or right_fragment is None
    ):
        return [], None

    detail = {
        "source_block_id":
            block.get(
                "block_id"
            ),
        "classification":
            "merged_two_column",
        "content_word_source":
            "original_stage1_words",
        "classification_word_count":
            evidence.get(
                "word_count"
            ),
        "original_word_count":
            evidence.get(
                "original_word_count"
            ),
        "ignored_noise_word_count":
            evidence.get(
                "ignored_noise_word_count"
            ),
        "left_fragment_id":
            left_fragment[
                "block_id"
            ],
        "right_fragment_id":
            right_fragment[
                "block_id"
            ],
        "left_word_count":
            len(left_words),
        "right_word_count":
            len(right_words),
        "bilateral_line_count":
            evidence.get(
                "bilateral_line_count"
            ),
        "gutter_evidence_line_count":
            evidence.get(
                "gutter_evidence_line_count"
            ),
        "gutter_evidence_ratio":
            evidence.get(
                "gutter_evidence_ratio"
            ),
        "median_gutter":
            evidence.get(
                "median_gutter"
            ),
    }

    return [
        left_fragment,
        right_fragment,
    ], detail


def build_reading_auto_remove_occurrences(
    noise_result: dict[str, Any],
) -> dict[int, list[dict[str, Any]]]:
    """
    收集动作标记为 auto_remove 的噪声记录。

    阅读顺序跳过独立成块且已确认的噪声，
    页面快照和页面结构保留原始证据。
    """
    result: dict[
        int,
        list[dict[str, Any]],
    ] = defaultdict(list)

    for candidate in noise_result.get(
        "noise_candidates",
        [],
    ):
        if not isinstance(candidate, dict):
            continue

        if candidate.get("action") != "auto_remove":
            continue

        candidate_type = str(
            candidate.get(
                "type",
                "",
            )
        )

        # 目前只有这两类具备足够的自动排除证据。
        if candidate_type not in {
            "page_number",
            "watermark",
        }:
            continue

        for occurrence in candidate.get(
            "occurrences",
            [],
        ):
            if not isinstance(occurrence, dict):
                continue

            page_number = occurrence.get(
                "page_number"
            )
            bbox = normalize_bbox(
                occurrence.get("bbox")
            )

            if (
                not isinstance(page_number, int)
                or bbox is None
            ):
                continue

            result[page_number].append(
                {
                    "candidate_id":
                        candidate.get(
                            "candidate_id"
                        ),
                    "candidate_type":
                        candidate_type,
                    "candidate_subtype":
                        candidate.get(
                            "subtype"
                        ),
                    "candidate_text":
                        candidate.get(
                            "text"
                        ),
                    "occurrence_text":
                        occurrence.get(
                            "text"
                        ),
                    "bbox":
                        bbox,
                }
            )

    return dict(result)


def compact_noise_text(
    value: Any,
) -> str:
    return re.sub(
        r"\s+",
        "",
        clean_text(value),
    )


def bbox_center_inside(
    inner: dict[str, float],
    outer: dict[str, float],
    tolerance: float = 2.0,
) -> bool:
    center_x = (
        inner["x0"]
        + inner["x1"]
    ) / 2.0

    center_y = (
        inner["top"]
        + inner["bottom"]
    ) / 2.0

    return point_inside_bbox(
        center_x,
        center_y,
        outer,
        tolerance,
    )


def original_block_bbox(
    block: dict[str, Any],
) -> dict[str, float] | None:
    """
    页面结构在 original_bbox 中保留越界前的坐标。
    boundary footer 判断优先使用 original_bbox，避免 clipped bbox 把越界证据抹掉。
    """
    original = normalize_bbox(
        block.get(
            "original_bbox"
        )
    )

    if original is not None:
        return original

    return block_bbox(
        block
    )


def recursive_contains_exact_string(
    value: Any,
    target: str,
) -> bool:
    if isinstance(value, str):
        return value == target

    if isinstance(value, dict):
        return any(
            recursive_contains_exact_string(
                item,
                target,
            )
            for item in value.values()
        )

    if isinstance(value, list):
        return any(
            recursive_contains_exact_string(
                item,
                target,
            )
            for item in value
        )

    return False


def block_is_cross_page_table_candidate(
    page: dict[str, Any],
    block: dict[str, Any],
) -> bool:
    """
    跨页表格候选沿用页面结构的判断。
    如果 页面结构中的 cross_page_table_candidates 中明确引用当前 block_id，
    就保守保留，不允许 boundary-footer 自动排除。
    """
    block_id = block.get(
        "block_id"
    )

    if not isinstance(
        block_id,
        str,
    ) or not block_id:
        return False

    candidates = page.get(
        "cross_page_table_candidates"
    )

    if candidates is None:
        return False

    return recursive_contains_exact_string(
        candidates,
        block_id,
    )


def boundary_footer_table_match(
    page: dict[str, Any],
    block: dict[str, Any],
) -> dict[str, Any] | None:
    """
    识别“物理结构像 table、语义用途却是页脚装饰条”的强几何模式。

    所有核心条件必须同时满足：
      1) table block
      2) 位于页面极底部
      3) 很薄
      4) 几乎横跨整页
      5) original bbox 实际越过页面底边
      6) 极少行
      7) 页面结构未标记为跨页表格候选

    水平越界不是绝对必需；若没有水平越界，则要求接近真正整页宽。
    """
    if block.get(
        "block_type"
    ) != "table":
        return None

    try:
        page_width = float(
            page.get(
                "width",
                0.0,
            )
            or 0.0
        )

        page_height = float(
            page.get(
                "height",
                0.0,
            )
            or 0.0
        )
    except (
        TypeError,
        ValueError,
    ):
        return None

    if (
        page_width <= 0
        or page_height <= 0
    ):
        return None

    bbox = original_block_bbox(
        block
    )

    if bbox is None:
        return None

    table_width = max(
        0.0,
        bbox["x1"] - bbox["x0"],
    )

    table_height = max(
        0.0,
        bbox["bottom"] - bbox["top"],
    )

    width_ratio = (
        table_width
        / page_width
    )

    height_ratio = (
        table_height
        / page_height
    )

    top_ratio = (
        bbox["top"]
        / page_height
    )

    bottom_overflow = (
        bbox["bottom"]
        - page_height
    )

    left_overflow = max(
        0.0,
        -bbox["x0"],
    )

    right_overflow = max(
        0.0,
        bbox["x1"] - page_width,
    )

    horizontal_overflow = (
        left_overflow
        >= BOUNDARY_FOOTER_HORIZONTAL_OVERFLOW_TOL
        or right_overflow
        >= BOUNDARY_FOOTER_HORIZONTAL_OVERFLOW_TOL
    )

    try:
        row_count = int(
            block.get(
                "row_count",
                0,
            )
            or 0
        )
    except (
        TypeError,
        ValueError,
    ):
        return None

    # 行数拿不到就不自动删，宁可保留。
    if row_count <= 0:
        return None

    if block_is_cross_page_table_candidate(
        page,
        block,
    ):
        return None

    near_bottom = (
        top_ratio
        >= BOUNDARY_FOOTER_TOP_MIN_RATIO
    )

    thin = (
        height_ratio
        <= BOUNDARY_FOOTER_MAX_HEIGHT_RATIO
    )

    near_full_width = (
        width_ratio
        >= BOUNDARY_FOOTER_MIN_WIDTH_RATIO
    )

    bottom_boundary_abnormal = (
        bottom_overflow
        >= BOUNDARY_FOOTER_MIN_BOTTOM_OVERFLOW
    )

    few_rows = (
        row_count
        <= BOUNDARY_FOOTER_MAX_ROWS
    )

    # 若没有左右越界，则必须更接近整页宽，避免误伤普通底部正文表。
    strong_horizontal_evidence = (
        horizontal_overflow
        or width_ratio
        >= BOUNDARY_FOOTER_STRONG_WIDTH_RATIO
    )

    if not (
        near_bottom
        and thin
        and near_full_width
        and bottom_boundary_abnormal
        and few_rows
        and strong_horizontal_evidence
    ):
        return None

    return {
        "reason":
            "boundary_footer_table",
        "classification":
            "boundary_footer_table",
        "action":
            "auto_remove_from_logical_flow",
        "evidence": {
            "top_ratio":
                round(
                    top_ratio,
                    4,
                ),
            "height_ratio":
                round(
                    height_ratio,
                    4,
                ),
            "width_ratio":
                round(
                    width_ratio,
                    4,
                ),
            "bottom_overflow":
                round(
                    bottom_overflow,
                    3,
                ),
            "left_overflow":
                round(
                    left_overflow,
                    3,
                ),
            "right_overflow":
                round(
                    right_overflow,
                    3,
                ),
            "row_count":
                row_count,
            "near_bottom":
                near_bottom,
            "thin":
                thin,
            "near_full_width":
                near_full_width,
            "bottom_boundary_abnormal":
                bottom_boundary_abnormal,
            "few_rows":
                few_rows,
            "horizontal_overflow":
                horizontal_overflow,
            "stage4_cross_page_candidate":
                False,
        },
    }


def standalone_auto_remove_block_match(
    block: dict[str, Any],
    raw_page: dict[str, Any],
    auto_remove_occurrences: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """
    只有“独立成块”的已确认噪声才从逻辑 reading order 排除。

    安全约束：
    - 仅处理 text block；
    - page number 必须与 occurrence 文本整体一致；
    - watermark 必须整块只由已确认的 watermark token 组成；
    - 混合正文 + watermark 的 block 不会被整块排除。
    """
    if block.get("block_type") != "text":
        return None

    bbox = block_bbox(block)

    if bbox is None:
        return None

    relevant = [
        item
        for item in auto_remove_occurrences
        if (
            isinstance(
                item.get("bbox"),
                dict,
            )
            and (
                bbox_center_inside(
                    item["bbox"],
                    bbox,
                    tolerance=2.0,
                )
                or bbox_center_inside(
                    bbox,
                    item["bbox"],
                    tolerance=2.0,
                )
            )
        )
    ]

    if not relevant:
        return None

    block_text = clean_text(
        block.get("text")
    )

    if not block_text:
        # 页面结构缺少文本时使用页面快照中的词。
        words = words_inside_block(
            raw_page,
            bbox,
            None,
        )

        block_text = clean_text(
            " ".join(
                item["text"]
                for item in words
            )
        )

    if not block_text:
        return None

    # --------------------------------------------------------------
    # 1. 独立页码：整块文本必须与已确认的噪声记录一致。
    #    这样不会误删：
    #    "48/65 This article is copyrighted ..."
    # --------------------------------------------------------------
    for item in relevant:
        if item.get(
            "candidate_type"
        ) != "page_number":
            continue

        occurrence_text = clean_text(
            item.get(
                "occurrence_text"
            )
        )

        if (
            occurrence_text
            and compact_noise_text(
                block_text
            )
            == compact_noise_text(
                occurrence_text
            )
        ):
            return {
                "reason":
                    "standalone_auto_remove_page_number",
                "candidate_ids": [
                    item.get(
                        "candidate_id"
                    )
                ],
                "candidate_types": [
                    "page_number"
                ],
                "matched_texts": [
                    occurrence_text
                ],
            }

    # --------------------------------------------------------------
    # 2. 独立水印块：
    #    block 的每个空格分隔 token 都必须来自当前页已确认的
    #    watermark occurrence；混有普通正文的 block 不会整块排除。
    #    判定依赖 occurrence 证据，不依赖任何固定水印字符值。
    # --------------------------------------------------------------
    watermark_items = [
        item
        for item in relevant
        if item.get(
            "candidate_type"
        ) == "watermark"
    ]

    watermark_texts = {
        clean_text(
            item.get(
                "occurrence_text"
            )
            or item.get(
                "candidate_text"
            )
        )
        for item in watermark_items
        if clean_text(
            item.get(
                "occurrence_text"
            )
            or item.get(
                "candidate_text"
            )
        )
    }

    block_tokens = [
        token
        for token in block_text.split(" ")
        if token
    ]

    if (
        watermark_texts
        and block_tokens
        and all(
            token in watermark_texts
            for token in block_tokens
        )
    ):
        matched_ids = sorted(
            {
                str(
                    item.get(
                        "candidate_id"
                    )
                )
                for item in watermark_items
                if clean_text(
                    item.get(
                        "occurrence_text"
                    )
                    or item.get(
                        "candidate_text"
                    )
                )
                in set(block_tokens)
            }
        )

        return {
            "reason":
                "standalone_auto_remove_watermark",
            "candidate_ids":
                matched_ids,
            "candidate_types": [
                "watermark"
            ],
            "matched_texts":
                sorted(
                    set(block_tokens)
                ),
        }

    return None


def prepare_reading_items(
    page: dict[str, Any],
    raw_page: dict[str, Any],
    ignored_noise_regions: list[dict[str, Any]] | None = None,
    auto_remove_occurrences: list[dict[str, Any]] | None = None,
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    width = float(
        page.get(
            "width",
            0.0,
        )
        or 0.0
    )

    profile = page.get(
        "page_profile",
        {},
    )

    if not isinstance(
        profile,
        dict,
    ):
        profile = {}

    multi_column = bool(
        profile.get(
            "multi_column",
            False,
        )
    )

    valid: list[
        dict[str, Any]
    ] = []

    invalid: list[
        dict[str, Any]
    ] = []

    split_details: list[
        dict[str, Any]
    ] = []

    wide_text_diagnostics: list[
        dict[str, Any]
    ] = []

    excluded_noise_blocks: list[
        dict[str, Any]
    ] = []

    effective_auto_remove_occurrences = (
        auto_remove_occurrences
        if isinstance(
            auto_remove_occurrences,
            list,
        )
        else []
    )

    for original_index, block in enumerate(
        structure_blocks(page)
    ):
        bbox = block_bbox(
            block
        )

        if bbox is None:
            invalid.append(
                {
                    "block_id":
                        block.get(
                            "block_id"
                        ),
                    "block_type":
                        block.get(
                            "block_type"
                        ),
                    "reason":
                        "invalid_or_missing_bbox",
                    "original_index":
                        original_index,
                }
            )
            continue

        boundary_table_match = (
            boundary_footer_table_match(
                page,
                block,
            )
        )

        if boundary_table_match is not None:
            excluded_noise_blocks.append(
                {
                    "block_id":
                        block.get(
                            "block_id"
                        ),
                    "block_type":
                        block.get(
                            "block_type"
                        ),
                    "bbox":
                        bbox,
                    "original_bbox":
                        original_block_bbox(
                            block
                        ),
                    "text_preview":
                        None,
                    "reason":
                        boundary_table_match.get(
                            "reason"
                        ),
                    "classification":
                        boundary_table_match.get(
                            "classification"
                        ),
                    "action":
                        boundary_table_match.get(
                            "action"
                        ),
                    "candidate_ids":
                        [],
                    "candidate_types": [
                        "boundary_footer_table"
                    ],
                    "matched_texts":
                        [],
                    "evidence":
                        boundary_table_match.get(
                            "evidence",
                            {},
                        ),
                    "original_index":
                        original_index,
                }
            )

            continue

        noise_match = (
            standalone_auto_remove_block_match(
                block,
                raw_page,
                effective_auto_remove_occurrences,
            )
        )

        if noise_match is not None:
            excluded_noise_blocks.append(
                {
                    "block_id":
                        block.get(
                            "block_id"
                        ),
                    "block_type":
                        block.get(
                            "block_type"
                        ),
                    "bbox":
                        bbox,
                    "text_preview":
                        clean_text(
                            block.get("text")
                        )[:160]
                        if clean_text(
                            block.get("text")
                        )
                        else None,
                    "reason":
                        noise_match.get(
                            "reason"
                        ),
                    "classification":
                        noise_match.get(
                            "reason"
                        ),
                    "action":
                        "auto_remove_from_logical_flow",
                    "candidate_ids":
                        noise_match.get(
                            "candidate_ids",
                            [],
                        ),
                    "candidate_types":
                        noise_match.get(
                            "candidate_types",
                            [],
                        ),
                    "matched_texts":
                        noise_match.get(
                            "matched_texts",
                            [],
                        ),
                    "evidence":
                        {},
                    "original_index":
                        original_index,
                }
            )

            continue

        role = reading_column_role(
            block=block,
            bbox=bbox,
            page_width=width,
            multi_column=multi_column,
        )

        # 只修这一种情况：
        # 多栏页 + text + 原本被几何规则判成 span。
        if (
            multi_column
            and role == "span"
            and block.get(
                "block_type"
            ) == "text"
        ):
            evidence = (
                classify_wide_text_block(
                    raw_page,
                    bbox,
                    width,
                    ignored_noise_regions,
                )
            )

            diagnostic = {
                key: value
                for key, value
                in evidence.items()
                if key != "_words"
            }

            diagnostic[
                "source_block_id"
            ] = block.get(
                "block_id"
            )

            wide_text_diagnostics.append(
                diagnostic
            )

            classification = str(
                evidence.get(
                    "classification",
                    "",
                )
            )

            if classification in {
                "noise_inflated_left",
                "noise_inflated_right",
            }:
                corrected_role = (
                    "left"
                    if classification.endswith(
                        "_left"
                    )
                    else "right"
                )

                valid.append(
                    {
                        "block":
                            block,
                        "bbox":
                            bbox,
                        "role":
                            corrected_role,
                        "original_index":
                            original_index,
                        "fragment_rank":
                            0,
                        "source_block_id":
                            block.get(
                                "block_id"
                            ),
                        "logical_fragment":
                            None,
                        "role_override_reason":
                            classification,
                    }
                )

                continue

            if (
                classification
                == "merged_two_column"
            ):
                fragments, detail = (
                    split_merged_two_column_block(
                        block,
                        evidence,
                        width,
                    )
                )

                if (
                    len(fragments) == 2
                    and detail
                    is not None
                ):
                    split_details.append(
                        detail
                    )

                    for (
                        fragment_rank,
                        fragment,
                    ) in enumerate(
                        fragments
                    ):
                        fragment_bbox = (
                            block_bbox(
                                fragment
                            )
                        )

                        if fragment_bbox is None:
                            continue

                        valid.append(
                            {
                                "block":
                                    fragment,
                                "bbox":
                                    fragment_bbox,
                                "role":
                                    fragment[
                                        "logical_fragment"
                                    ],
                                "original_index":
                                    original_index,
                                "fragment_rank":
                                    fragment_rank,
                                "source_block_id":
                                    block.get(
                                        "block_id"
                                    ),
                                "logical_fragment":
                                    fragment[
                                        "logical_fragment"
                                    ],
                                "role_override_reason":
                                    None,
                            }
                        )

                    continue

        valid.append(
            {
                "block": block,
                "bbox": bbox,
                "role": role,
                "original_index":
                    original_index,
                "fragment_rank": 0,
                "source_block_id":
                    block.get(
                        "block_id"
                    ),
                "logical_fragment":
                    None,
                "role_override_reason":
                    None,
            }
        )

    return (
        valid,
        invalid,
        split_details,
        wide_text_diagnostics,
        excluded_noise_blocks,
    )


def order_single_column(
    items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    return sorted(
        items,
        key=base_spatial_key,
    )


def order_column_band(
    items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """
    一个没有跨栏 separator 的 band 中：

        左栏：上 → 下
        然后
        右栏：上 → 下

    若存在 unknown，则最后按普通空间顺序保守附加。
    """
    left = sorted(
        [
            item
            for item in items
            if item["role"] == "left"
        ],
        key=column_key,
    )

    right = sorted(
        [
            item
            for item in items
            if item["role"] == "right"
        ],
        key=column_key,
    )

    unknown = sorted(
        [
            item
            for item in items
            if item["role"]
            not in {
                "left",
                "right",
            }
        ],
        key=base_spatial_key,
    )

    return (
        left
        + right
        + unknown
    )


def order_multi_column(
    items: list[dict[str, Any]],
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    """
    多栏页按“跨栏 block 作为 separator”的方式恢复：

        [跨栏标题]
        左栏 → 右栏
        [跨栏表格/图片]
        左栏 → 右栏

    如果普通栏 block 与 span block 在纵向明显重叠，
    不强行假装确定，记录 ambiguity。
    """
    ancillary_items = [
        item
        for item in items
        if item.get(
            "flow_role"
        )
        == "ancillary"
    ]

    main_items = [
        item
        for item in items
        if item.get(
            "flow_role"
        )
        != "ancillary"
    ]

    spans = sorted(
        [
            item
            for item in main_items
            if item["role"] == "span"
        ],
        key=base_spatial_key,
    )

    column_items = [
        item
        for item in main_items
        if item["role"] != "span"
    ]

    ordered: list[
        dict[str, Any]
    ] = []

    ambiguities: list[
        dict[str, Any]
    ] = []

    remaining = list(
        column_items
    )

    for span in spans:
        span_bbox = span["bbox"]

        before: list[
            dict[str, Any]
        ] = []

        overlapping: list[
            dict[str, Any]
        ] = []

        after: list[
            dict[str, Any]
        ] = []

        for item in remaining:
            bbox = item["bbox"]

            if (
                bbox["bottom"]
                <=
                span_bbox["top"]
                +
                READING_VERTICAL_OVERLAP_TOLERANCE
            ):
                before.append(
                    item
                )
                continue

            if (
                bbox["top"]
                >=
                span_bbox["bottom"]
                -
                READING_VERTICAL_OVERLAP_TOLERANCE
            ):
                after.append(
                    item
                )
                continue

            overlapping.append(
                item
            )

        ordered.extend(
            order_column_band(
                before
            )
        )

        if overlapping:
            ambiguities.append(
                {
                    "span_block_id":
                        span["block"].get(
                            "block_id"
                        ),
                    "overlapping_block_ids":
                        [
                            item[
                                "block"
                            ].get(
                                "block_id"
                            )
                            for item
                            in overlapping
                        ],
                    "reason":
                        "column_block_vertically_overlaps_span_block",
                }
            )

            # 无法确定的部分只按普通空间顺序放在 span 前，
            # 并明确标记 ambiguity，不做虚假高置信推断。
            ordered.extend(
                sorted(
                    overlapping,
                    key=base_spatial_key,
                )
            )

        ordered.append(
            span
        )

        remaining = after

    ordered.extend(
        order_column_band(
            remaining
        )
    )

    # bottom ancillary 不删除，但必须在主正文左右栏都完成后再输出。
    if ancillary_items:
        ordered.extend(
            order_column_band(
                ancillary_items
            )
        )

    return (
        ordered,
        ambiguities,
    )


def reading_item_record(
    item: dict[str, Any],
    reading_order: int,
) -> dict[str, Any]:
    block = item["block"]
    bbox = item["bbox"]

    text = clean_text(
        block.get(
            "text",
            "",
        )
    )

    if len(text) > 100:
        text = (
            text[:97]
            + "..."
        )

    return {
        "reading_order":
            reading_order,
        "block_id":
            block.get(
                "block_id"
            ),
        "source_block_id":
            item.get(
                "source_block_id"
            )
            or block.get(
                "source_block_id"
            )
            or block.get(
                "block_id"
            ),
        "logical_fragment":
            item.get(
                "logical_fragment"
            )
            or block.get(
                "logical_fragment"
            ),
        "block_type":
            block.get(
                "block_type"
            ),
        "column_role":
            item.get(
                "role"
            ),
        "role_override_reason":
            item.get(
                "role_override_reason"
            ),
        "flow_role":
            item.get(
                "flow_role",
                "main",
            ),
        "median_font_size":
            item.get(
                "median_font_size"
            ),
        "bbox":
            bbox,
        "source_word_indices":
            [
                int(value)
                for value in (
                    item.get("source_word_indices")
                    or block.get("source_word_indices")
                    or []
                )
                if isinstance(value, int)
            ],
        "text_preview":
            text
            if text
            else None,
        "original_index":
            item.get(
                "original_index"
            ),
    }


def build_page_reading_order(
    page: dict[str, Any],
    raw_page: dict[str, Any],
    ignored_noise_regions: list[dict[str, Any]] | None = None,
    auto_remove_occurrences: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    page_number = int(
        page["page_number"]
    )

    profile = page.get(
        "page_profile",
        {},
    )

    if not isinstance(
        profile,
        dict,
    ):
        profile = {}

    multi_column = bool(
        profile.get(
            "multi_column",
            False,
        )
    )

    (
        items,
        invalid,
        split_details,
        wide_text_diagnostics,
        excluded_noise_blocks,
    ) = prepare_reading_items(
        page,
        raw_page,
        ignored_noise_regions,
        auto_remove_occurrences,
    )

    ambiguities: list[
        dict[str, Any]
    ] = []

    bottom_flow_diagnostics: dict[
        str,
        Any,
    ] = {
        "status": "not_applicable",
        "ancillary_count": 0,
        "footer_text_excluded_count": 0,
    }

    ancillary_items: list[
        dict[str, Any]
    ] = []

    footer_text_excluded: list[
        dict[str, Any]
    ] = []

    if multi_column:
        (
            items,
            ancillary_items,
            footer_text_excluded,
            bottom_flow_diagnostics,
        ) = classify_bottom_flows(
            page,
            raw_page,
            items,
            ignored_noise_regions,
        )

        if footer_text_excluded:
            excluded_noise_blocks.extend(
                footer_text_excluded
            )

        ordered, ambiguities = (
            order_multi_column(
                items
            )
        )

        mode = (
            "two_column_gutter_aware_bottom_flow"
        )

    else:
        ordered = (
            order_single_column(
                items
            )
        )

        mode = "single_column_spatial"

    records = [
        reading_item_record(
            item,
            reading_order=index,
        )
        for index, item
        in enumerate(
            ordered,
            start=1,
        )
    ]

    # v0.2.1 中 split 本身就意味着逻辑 reading units
    # 单独记录对原始结构块的拆分情况。
    logical_split = bool(
        split_details
    )

    original_ids = [
        item["block"].get(
            "block_id"
        )
        for item in items
        if not item.get(
            "logical_fragment"
        )
    ]

    ordered_unsplit_ids = [
        item["block"].get(
            "block_id"
        )
        for item in ordered
        if not item.get(
            "logical_fragment"
        )
    ]

    reordered_without_split = (
        ordered_unsplit_ids
        != original_ids
    )

    reordered = (
        logical_split
        or reordered_without_split
    )

    if invalid:
        status = "partial"
        confidence = "low"

    elif ambiguities:
        status = "partial"
        confidence = "low"

    elif multi_column:
        status = "resolved"
        confidence = "medium"

    else:
        status = "resolved"
        confidence = "high"

    role_counts: dict[
        str,
        int,
    ] = defaultdict(int)

    for item in items:
        role_counts[
            str(item["role"])
        ] += 1

    true_span_text_count = sum(
        1
        for item
        in wide_text_diagnostics
        if item.get(
            "classification"
        )
        == "true_span"
    )

    noise_inflated_left_count = sum(
        1
        for item
        in wide_text_diagnostics
        if item.get(
            "classification"
        )
        == "noise_inflated_left"
    )

    noise_inflated_right_count = sum(
        1
        for item
        in wide_text_diagnostics
        if item.get(
            "classification"
        )
        == "noise_inflated_right"
    )

    insufficient_span_text_count = sum(
        1
        for item
        in wide_text_diagnostics
        if item.get(
            "classification"
        )
        == "insufficient"
    )

    return {
        "page_number":
            page_number,
        "multi_column":
            multi_column,
        "document_structure":
            page.get(
                "document_structure",
                {},
            ),
        "mode":
            mode,
        "status":
            status,
        "confidence":
            confidence,
        "block_count":
            len(
                structure_blocks(
                    page
                )
            ),
        "logical_unit_count":
            len(items),
        "ordered_block_count":
            len(records),
        "invalid_block_count":
            len(invalid),
        "excluded_noise_block_count":
            len(excluded_noise_blocks),
        "ancillary_block_count":
            len(ancillary_items),
        "footer_text_excluded_count":
            len(footer_text_excluded),
        "ambiguity_count":
            len(ambiguities),
        "reordered_from_stage4":
            reordered,
        "reordered_without_split":
            reordered_without_split,
        "split_source_block_count":
            len(split_details),
        "logical_fragment_count":
            len(split_details) * 2,
        "true_span_text_count":
            true_span_text_count,
        "noise_inflated_left_count":
            noise_inflated_left_count,
        "noise_inflated_right_count":
            noise_inflated_right_count,
        "insufficient_span_text_count":
            insufficient_span_text_count,
        "column_role_counts":
            dict(role_counts),
        "reading_order":
            records,
        "split_details":
            split_details,
        "wide_text_diagnostics":
            wide_text_diagnostics,
        "invalid_blocks":
            invalid,
        "excluded_noise_blocks":
            excluded_noise_blocks,
        "bottom_flow_diagnostics":
            bottom_flow_diagnostics,
        "ambiguities":
            ambiguities,

        # 将已确认的水印区域传给段落重建。
        # 段落重建仅在字符几何精确匹配后清理受污染的原始词；
        # layout_container 也只替换完整、已确认污染的 raw word。
        "ignored_noise_regions":
            list(
                ignored_noise_regions
                or []
            ),

        # 为阅读顺序生成逻辑片段，保留原始页面结构块。
        "blocks_modified":
            False,
    }


def build_reading_order_result(
    structure: dict[str, Any],
    snapshot_pages: dict[int, dict[str, Any]],
    noise_result: dict[str, Any],
) -> dict[str, Any]:
    """恢复各页块的逻辑阅读顺序并汇总复杂布局风险。"""
    noise_regions = build_reading_noise_regions(
        noise_result
    )

    auto_remove_occurrences = (
        build_reading_auto_remove_occurrences(
            noise_result
        )
    )

    pages = [
        build_page_reading_order(
            page,
            snapshot_pages.get(
                int(page["page_number"]),
                {},
            ),
            noise_regions.get(
                int(page["page_number"]),
                [],
            ),
            auto_remove_occurrences.get(
                int(page["page_number"]),
                [],
            ),
        )
        for page
        in structure.get(
            "pages",
            []
        )
        if isinstance(
            page,
            dict,
        )
    ]

    status_counts: dict[
        str,
        int,
    ] = defaultdict(int)

    mode_counts: dict[
        str,
        int,
    ] = defaultdict(int)

    multi_column_pages = 0
    reordered_pages = 0
    total_ambiguities = 0
    total_invalid = 0
    total_excluded_noise_blocks = 0
    total_excluded_page_number_blocks = 0
    total_excluded_watermark_blocks = 0
    total_excluded_boundary_footer_table_blocks = 0
    total_excluded_boundary_footer_text_blocks = 0
    total_ancillary_blocks = 0
    total_split_sources = 0
    total_logical_fragments = 0
    total_true_span_text = 0
    total_noise_inflated_left = 0
    total_noise_inflated_right = 0
    total_insufficient_span_text = 0
    total_noise_regions = sum(
        len(items)
        for items in noise_regions.values()
    )
    pages_with_noise_regions = len(
        noise_regions
    )

    for page in pages:
        status_counts[
            str(page["status"])
        ] += 1

        mode_counts[
            str(page["mode"])
        ] += 1

        if page[
            "multi_column"
        ]:
            multi_column_pages += 1

        if page[
            "reordered_from_stage4"
        ]:
            reordered_pages += 1

        total_ambiguities += int(
            page[
                "ambiguity_count"
            ]
        )

        total_invalid += int(
            page[
                "invalid_block_count"
            ]
        )

        excluded_blocks = page.get(
            "excluded_noise_blocks",
            [],
        )

        total_excluded_noise_blocks += len(
            excluded_blocks
        )

        for excluded in excluded_blocks:
            candidate_types = set(
                excluded.get(
                    "candidate_types",
                    [],
                )
            )

            if "page_number" in candidate_types:
                total_excluded_page_number_blocks += 1

            if "watermark" in candidate_types:
                total_excluded_watermark_blocks += 1

            if (
                "boundary_footer_table"
                in candidate_types
            ):
                total_excluded_boundary_footer_table_blocks += 1

            if (
                "boundary_footer_text"
                in candidate_types
            ):
                total_excluded_boundary_footer_text_blocks += 1

        total_ancillary_blocks += int(
            page.get(
                "ancillary_block_count",
                0,
            )
        )

        total_split_sources += int(
            page.get(
                "split_source_block_count",
                0,
            )
        )

        total_logical_fragments += int(
            page.get(
                "logical_fragment_count",
                0,
            )
        )

        total_true_span_text += int(
            page.get(
                "true_span_text_count",
                0,
            )
        )

        total_noise_inflated_left += int(
            page.get(
                "noise_inflated_left_count",
                0,
            )
        )

        total_noise_inflated_right += int(
            page.get(
                "noise_inflated_right_count",
                0,
            )
        )

        total_insufficient_span_text += int(
            page.get(
                "insufficient_span_text_count",
                0,
            )
        )

    return {
        "stage": "6.2",
        "version": READING_ORDER_VERSION,
        "pipeline_version": PIPELINE_VERSION,
        "source_file":
            structure.get(
                "source_file"
            ),
        "page_count":
            len(pages),
        "multi_column_pages":
            multi_column_pages,
        "reordered_pages":
            reordered_pages,
        "status_counts":
            dict(status_counts),
        "mode_counts":
            dict(mode_counts),
        "ambiguity_count":
            total_ambiguities,
        "invalid_block_count":
            total_invalid,
        "excluded_noise_block_count":
            total_excluded_noise_blocks,
        "excluded_page_number_block_count":
            total_excluded_page_number_blocks,
        "excluded_watermark_block_count":
            total_excluded_watermark_blocks,
        "excluded_boundary_footer_table_block_count":
            total_excluded_boundary_footer_table_blocks,
        "excluded_boundary_footer_text_block_count":
            total_excluded_boundary_footer_text_blocks,
        "ancillary_block_count":
            total_ancillary_blocks,
        "split_source_block_count":
            total_split_sources,
        "logical_fragment_count":
            total_logical_fragments,
        "true_span_text_count":
            total_true_span_text,
        "noise_inflated_left_count":
            total_noise_inflated_left,
        "noise_inflated_right_count":
            total_noise_inflated_right,
        "insufficient_span_text_count":
            total_insufficient_span_text,
        "ignored_watermark_region_count":
            total_noise_regions,
        "pages_with_ignored_watermark_regions":
            pages_with_noise_regions,
        "pages":
            pages,

        # 明确：这不是最终 Quality Gate。
        "quality_gate_completed":
            False,
        "text_modified":
            False,
        "stage_status": {
            "algorithm_baseline":
                READING_ORDER_VERSION,
            "sealed":
                False,
            "scope":
                "native_normal_page_reading_order",
            "complex_layout_policy":
                "keep_partial_for_quality_gate_fallback",
        },
    }
