"""
判断相邻页正文是否连续，并以物理段落为依据创建逻辑段落。

跨页合并仅在同一章节的普通单栏正文中进行，结果保留来源页和物理段落标识。
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from typing import Any

from .paragraph_lines import (
    layout_is_enumeration_line,
    layout_is_heading_like_line,
    normalize_preserved_line,
    paragraph_bbox_area,
    paragraph_bbox_intersection_area,
)
from .shared import (
    CROSS_PAGE_VERSION,
    PIPELINE_VERSION,
    clean_text,
    median_number,
)


# v0.1.0 采用“高精度优先”的保守策略：
# 宁可漏掉一部分真正跨页段落，也不把两个独立段落错误粘在一起。
CROSS_PAGE_ALLOWED_ZONE_TYPES = {
    "semi_free",
}

CROSS_PAGE_PREV_LAST_LINE_MIN_BOTTOM_RATIO = 0.68
CROSS_PAGE_NEXT_FIRST_LINE_MAX_TOP_RATIO = 0.30

# 上一页尾行需要基本铺满正文行宽，说明它更像是“被分页截断”的连续行，
# 而不是一个自然结束的短尾行。
CROSS_PAGE_PREV_LAST_LINE_MIN_FILL_RATIO = 0.72

# 下一页第一行如果相对正文左边界有明显首行缩进，更像新段落。
# 单位使用该页 median word height，避免绑定固定 pt。
CROSS_PAGE_NEXT_FIRST_LINE_MAX_INDENT_HEIGHT_RATIO = 1.25

# paragraph 长度不再作为 hard gate。
# 跨页时上一页/下一页 fragment 天然可能只有一行，
# “短”本身不能区分正文 continuation 与图注/标题。
# 长度仅保留为审计指标，真正的结构保护交给：
# 结构边界、句末标点、页边几何、缩进和非文本边界。
# 强句末标点：继续保守处理。
# 即使现实中同一自然段也可能恰好在分页前结束一句，
# 这里仍先拒绝，优先保证 precision。
CROSS_PAGE_STRONG_TERMINALS = set(
    "。！？!?；;：:."
)


def structure_value(
    reading_page: dict[str, Any],
    key: str,
) -> Any:
    structure = reading_page.get(
        "document_structure",
        {},
    )

    if not isinstance(
        structure,
        dict,
    ):
        return None

    return structure.get(
        key
    )


def paragraph_text(
    paragraph: dict[str, Any],
) -> str:
    return clean_text(
        paragraph.get(
            "text_with_linebreaks",
            "",
        )
    )


def is_plain_native_paragraph(
    paragraph: dict[str, Any],
) -> bool:
    """
    跨页续接要求来源和阅读流属性可靠。

    注意：
    页内段落的 is_geometric_heading 是弱几何标签，
    在页边界处会因为“只剩一两行 / bbox 特殊”而大量误报。
    跨页续接按独立的文本边界规则判断。

    真正的跨页结构保护由后续独立规则完成：
    - 下一页标题 / 编号项识别；
    - 最小段落长度；
    - 页边界几何；
    - table / image / vector 边界保护；
    - partial / multi-column / layout_container 排除。
    """
    return (
        paragraph.get(
            "flow_role"
        )
        == "main"
        and paragraph.get(
            "column_role"
        )
        == "single"
        and paragraph.get(
            "source_kinds"
        )
        == ["native_text"]
        and not paragraph.get(
            "uses_synthetic_geometry"
        )
    )


def find_paragraph_by_id(
    page: dict[str, Any],
    paragraph_id: str,
) -> dict[str, Any] | None:
    for paragraph in page.get(
        "paragraphs",
        [],
    ):
        if (
            paragraph.get(
                "paragraph_id"
            )
            == paragraph_id
        ):
            return paragraph

    return None


def boundary_paragraph(
    page: dict[str, Any],
    *,
    side: str,
) -> dict[str, Any] | None:
    """
    只允许真正位于 page logical flow 边缘的 paragraph。

    prev page：最后一个 flow unit 必须就是 paragraph。
    next page：第一个 flow unit 必须就是 paragraph。

    如果边界存在 table/image/vector，则本阶段直接不跨过去。
    """
    units = [
        unit
        for unit in page.get(
            "flow_units",
            []
        )
        if isinstance(
            unit,
            dict,
        )
    ]

    if not units:
        return None

    unit = (
        units[-1]
        if side == "tail"
        else units[0]
    )

    if (
        unit.get(
            "unit_type"
        )
        != "paragraph"
    ):
        return None

    paragraph_id = str(
        unit.get(
            "paragraph_id"
        )
        or ""
    )

    if not paragraph_id:
        return None

    return find_paragraph_by_id(
        page,
        paragraph_id,
    )


def line_matches_paragraph_edge(
    line: dict[str, Any],
    paragraph: dict[str, Any],
    *,
    side: str,
) -> bool:
    paragraph_lines = paragraph.get(
        "lines",
        [],
    )

    if not paragraph_lines:
        return False

    target_text = clean_text(
        paragraph_lines[-1]
        if side == "tail"
        else paragraph_lines[0]
    )

    if not target_text:
        return False

    if clean_text(
        line.get(
            "text",
            "",
        )
    ) != target_text:
        return False

    paragraph_bbox = paragraph.get(
        "bbox"
    )
    line_bbox = line.get(
        "bbox"
    )

    if not isinstance(
        paragraph_bbox,
        dict,
    ) or not isinstance(
        line_bbox,
        dict,
    ):
        return False

    line_area = paragraph_bbox_area(
        line_bbox
    )

    if line_area <= 0:
        return False

    overlap = paragraph_bbox_intersection_area(
        line_bbox,
        paragraph_bbox,
    )

    return (
        overlap / line_area
        >= 0.80
    )


def find_boundary_line(
    page: dict[str, Any],
    paragraph: dict[str, Any],
    *,
    side: str,
) -> dict[str, Any] | None:
    candidates = [
        line
        for line in page.get(
            "lines",
            []
        )
        if (
            isinstance(
                line,
                dict,
            )
            and line_matches_paragraph_edge(
                line,
                paragraph,
                side=side,
            )
        )
    ]

    if not candidates:
        return None

    if side == "tail":
        return max(
            candidates,
            key=lambda line: float(
                line.get(
                    "bbox",
                    {},
                ).get(
                    "top",
                    0.0,
                )
            ),
        )

    return min(
        candidates,
        key=lambda line: float(
            line.get(
                "bbox",
                {},
            ).get(
                "top",
                0.0,
            )
        ),
    )


def quantile(
    values: list[float],
    q: float,
) -> float | None:
    if not values:
        return None

    ordered = sorted(
        values
    )

    if len(ordered) == 1:
        return ordered[0]

    position = (
        max(
            0.0,
            min(
                1.0,
                q,
            ),
        )
        * (
            len(ordered)
            - 1
        )
    )

    lo = int(
        math.floor(
            position
        )
    )
    hi = int(
        math.ceil(
            position
        )
    )

    if lo == hi:
        return ordered[lo]

    fraction = (
        position
        - lo
    )

    return (
        ordered[lo]
        * (
            1.0
            - fraction
        )
        + ordered[hi]
        * fraction
    )


def page_body_geometry(
    page: dict[str, Any],
) -> dict[str, float] | None:
    """
    只使用 main + single + native logical lines 估计该页正文行盒。

    body_right 用 x1 的 75% 分位而不是 max，
    避免一个异常长行把正文右边界拉偏。
    """
    lines = [
        line
        for line in page.get(
            "lines",
            []
        )
        if (
            isinstance(
                line,
                dict,
            )
            and line.get(
                "flow_role"
            )
            == "main"
            and line.get(
                "column_role"
            )
            == "single"
            and line.get(
                "stage63_source_kind"
            )
            == "native_text"
            and isinstance(
                line.get(
                    "bbox"
                ),
                dict,
            )
        )
    ]

    if not lines:
        return None

    x0s = [
        float(
            line["bbox"]["x0"]
        )
        for line in lines
    ]

    x1s = [
        float(
            line["bbox"]["x1"]
        )
        for line in lines
    ]

    heights = [
        max(
            1.0,
            float(
                line["bbox"]["bottom"]
            )
            - float(
                line["bbox"]["top"]
            ),
        )
        for line in lines
    ]

    body_left = median_number(
        x0s
    )
    body_right = quantile(
        x1s,
        0.75,
    )
    line_height = median_number(
        heights
    )

    if (
        body_left is None
        or body_right is None
        or line_height is None
        or body_right
        <= body_left
    ):
        return None

    return {
        "body_left":
            float(
                body_left
            ),
        "body_right":
            float(
                body_right
            ),
        "line_height":
            float(
                line_height
            ),
    }


def strip_closing_marks(
    text: str,
) -> str:
    value = text.rstrip()

    closing_marks = (
        "\"'”’》」』】）)]}"
    )

    while (
        value
        and value[-1]
        in closing_marks
    ):
        value = value[:-1].rstrip()

    return value


def ends_with_strong_terminal(
    paragraph: dict[str, Any],
) -> bool:
    text = strip_closing_marks(
        paragraph_text(
            paragraph
        )
    )

    return bool(
        text
        and text[-1]
        in CROSS_PAGE_STRONG_TERMINALS
    )


def starts_structural_boundary(
    paragraph: dict[str, Any],
) -> bool:
    text = paragraph_text(
        paragraph
    )

    if not text:
        return True

    first_line = (
        paragraph.get(
            "lines",
            [text],
        )[0]
        if paragraph.get(
            "lines"
        )
        else text
    )

    first_line = normalize_preserved_line(
        first_line
    )

    if not first_line:
        return True

    if layout_is_enumeration_line(
        first_line
    ):
        return True

    if layout_is_heading_like_line(
        first_line
    ):
        return True

    # 补充通用结构开头，不绑定具体模板标题。
    if re.match(
        r"^(?:"
        r"[（(][一二三四五六七八九十百]+[）)]"
        r"|"
        r"第[一二三四五六七八九十百\d]+[章节部分篇]"
        r"|"
        r"\d+(?:\.\d+){1,4}\s+"
        r"|"
        r"[•●▪■]\s*"
        r")",
        first_line,
    ):
        return True

    return False


def candidate_metrics(
    prev_page: dict[str, Any],
    next_page: dict[str, Any],
    prev_paragraph: dict[str, Any],
    next_paragraph: dict[str, Any],
    prev_raw_page: dict[str, Any],
    next_raw_page: dict[str, Any],
) -> dict[str, Any]:
    prev_line = find_boundary_line(
        prev_page,
        prev_paragraph,
        side="tail",
    )

    next_line = find_boundary_line(
        next_page,
        next_paragraph,
        side="head",
    )

    prev_geometry = (
        page_body_geometry(
            prev_page
        )
    )

    next_geometry = (
        page_body_geometry(
            next_page
        )
    )

    metrics: dict[str, Any] = {
        "prev_boundary_line_found":
            prev_line is not None,
        "next_boundary_line_found":
            next_line is not None,
        "prev_body_geometry_found":
            prev_geometry is not None,
        "next_body_geometry_found":
            next_geometry is not None,
    }

    if (
        prev_line is None
        or next_line is None
        or prev_geometry is None
        or next_geometry is None
    ):
        return metrics

    prev_height = float(
        prev_raw_page.get(
            "height",
            0.0,
        )
        or 0.0
    )
    next_height = float(
        next_raw_page.get(
            "height",
            0.0,
        )
        or 0.0
    )

    if (
        prev_height <= 0
        or next_height <= 0
    ):
        metrics[
            "page_size_valid"
        ] = False
        return metrics

    metrics[
        "page_size_valid"
    ] = True

    prev_bbox = prev_line[
        "bbox"
    ]
    next_bbox = next_line[
        "bbox"
    ]

    prev_bottom_ratio = (
        float(
            prev_bbox[
                "bottom"
            ]
        )
        / prev_height
    )

    next_top_ratio = (
        float(
            next_bbox[
                "top"
            ]
        )
        / next_height
    )

    prev_body_width = max(
        1.0,
        (
            prev_geometry[
                "body_right"
            ]
            - prev_geometry[
                "body_left"
            ]
        ),
    )

    prev_fill_ratio = (
        float(
            prev_bbox[
                "x1"
            ]
        )
        - prev_geometry[
            "body_left"
        ]
    ) / prev_body_width

    prev_fill_ratio = max(
        0.0,
        min(
            1.5,
            prev_fill_ratio,
        ),
    )

    next_indent = (
        float(
            next_bbox[
                "x0"
            ]
        )
        - next_geometry[
            "body_left"
        ]
    )

    next_indent_height_ratio = (
        next_indent
        / max(
            1.0,
            next_geometry[
                "line_height"
            ],
        )
    )

    metrics.update(
        {
            "prev_last_line_bottom_ratio":
                round(
                    prev_bottom_ratio,
                    4,
                ),
            "next_first_line_top_ratio":
                round(
                    next_top_ratio,
                    4,
                ),
            "prev_last_line_fill_ratio":
                round(
                    prev_fill_ratio,
                    4,
                ),
            "next_first_line_indent_height_ratio":
                round(
                    next_indent_height_ratio,
                    4,
                ),
            "prev_body_left":
                round(
                    prev_geometry[
                        "body_left"
                    ],
                    3,
                ),
            "prev_body_right":
                round(
                    prev_geometry[
                        "body_right"
                    ],
                    3,
                ),
            "next_body_left":
                round(
                    next_geometry[
                        "body_left"
                    ],
                    3,
                ),
            "next_body_right":
                round(
                    next_geometry[
                        "body_right"
                    ],
                    3,
                ),
        }
    )

    return metrics


def evaluate_boundary(
    prev_page: dict[str, Any],
    next_page: dict[str, Any],
    prev_reading_page: dict[str, Any],
    next_reading_page: dict[str, Any],
    prev_raw_page: dict[str, Any],
    next_raw_page: dict[str, Any],
) -> dict[str, Any]:
    prev_page_number = int(
        prev_page[
            "page_number"
        ]
    )
    next_page_number = int(
        next_page[
            "page_number"
        ]
    )

    result: dict[str, Any] = {
        "edge_id":
            (
                f"p{prev_page_number:04d}"
                f"_to_p{next_page_number:04d}"
            ),
        "from_page":
            prev_page_number,
        "to_page":
            next_page_number,
        "decision":
            "rejected",
        "confidence":
            "none",
        "reason":
            None,
        "metrics":
            {},
    }

    if (
        next_page_number
        != prev_page_number + 1
    ):
        result[
            "reason"
        ] = "not_adjacent_pages"
        return result

    if (
        prev_page.get(
            "status"
        )
        != "completed"
        or next_page.get(
            "status"
        )
        != "completed"
    ):
        result[
            "reason"
        ] = "page_not_completed"
        return result

    prev_section = structure_value(
        prev_reading_page,
        "section_id",
    )
    next_section = structure_value(
        next_reading_page,
        "section_id",
    )

    if (
        not prev_section
        or not next_section
        or prev_section
        != next_section
    ):
        result[
            "reason"
        ] = "section_mismatch_or_missing"
        return result

    prev_zone = structure_value(
        prev_reading_page,
        "zone_type",
    )
    next_zone = structure_value(
        next_reading_page,
        "zone_type",
    )

    if (
        prev_zone
        != next_zone
        or prev_zone
        not in CROSS_PAGE_ALLOWED_ZONE_TYPES
    ):
        result[
            "reason"
        ] = "zone_not_allowed"
        return result

    prev_paragraph = (
        boundary_paragraph(
            prev_page,
            side="tail",
        )
    )
    next_paragraph = (
        boundary_paragraph(
            next_page,
            side="head",
        )
    )

    if (
        prev_paragraph is None
        or next_paragraph is None
    ):
        result[
            "reason"
        ] = "non_text_boundary_or_missing_paragraph"
        return result

    result[
        "from_paragraph_id"
    ] = prev_paragraph.get(
        "paragraph_id"
    )
    result[
        "to_paragraph_id"
    ] = next_paragraph.get(
        "paragraph_id"
    )

    result[
        "from_preview"
    ] = paragraph_text(
        prev_paragraph
    )[-180:]

    result[
        "to_preview"
    ] = paragraph_text(
        next_paragraph
    )[:180]

    if (
        not is_plain_native_paragraph(
            prev_paragraph
        )
        or not is_plain_native_paragraph(
            next_paragraph
        )
    ):
        result[
            "reason"
        ] = "not_plain_native_paragraph"
        return result

    prev_text = paragraph_text(
        prev_paragraph
    )
    next_text = paragraph_text(
        next_paragraph
    )

    # 长度只用于诊断，不再作为跨页 continuation 的硬拒绝条件。
    # 页边界 fragment 只有一行是正常现象；直接按字符数过滤会误杀真实续接。
    result[
        "text_metrics"
    ] = {
        "prev_char_count":
            len(prev_text),
        "next_char_count":
            len(next_text),
    }

    if starts_structural_boundary(
        next_paragraph
    ):
        result[
            "reason"
        ] = "next_starts_structural_boundary"
        return result

    if ends_with_strong_terminal(
        prev_paragraph
    ):
        result[
            "reason"
        ] = "prev_ends_strong_terminal"
        return result

    metrics = candidate_metrics(
        prev_page,
        next_page,
        prev_paragraph,
        next_paragraph,
        prev_raw_page,
        next_raw_page,
    )

    result[
        "metrics"
    ] = metrics

    required_metric_flags = (
        "prev_boundary_line_found",
        "next_boundary_line_found",
        "prev_body_geometry_found",
        "next_body_geometry_found",
        "page_size_valid",
    )

    if not all(
        metrics.get(
            key
        )
        for key in required_metric_flags
    ):
        result[
            "reason"
        ] = "insufficient_geometry_evidence"
        return result

    if (
        float(
            metrics[
                "prev_last_line_bottom_ratio"
            ]
        )
        < CROSS_PAGE_PREV_LAST_LINE_MIN_BOTTOM_RATIO
    ):
        result[
            "reason"
        ] = "prev_text_not_near_page_bottom"
        return result

    if (
        float(
            metrics[
                "next_first_line_top_ratio"
            ]
        )
        > CROSS_PAGE_NEXT_FIRST_LINE_MAX_TOP_RATIO
    ):
        result[
            "reason"
        ] = "next_text_not_near_page_top"
        return result

    if (
        float(
            metrics[
                "prev_last_line_fill_ratio"
            ]
        )
        < CROSS_PAGE_PREV_LAST_LINE_MIN_FILL_RATIO
    ):
        result[
            "reason"
        ] = "prev_last_line_too_short"
        return result

    if (
        float(
            metrics[
                "next_first_line_indent_height_ratio"
            ]
        )
        > CROSS_PAGE_NEXT_FIRST_LINE_MAX_INDENT_HEIGHT_RATIO
    ):
        result[
            "reason"
        ] = "next_first_line_looks_indented"
        return result

    result[
        "decision"
    ] = "confirmed"
    result[
        "confidence"
    ] = "high"
    result[
        "reason"
    ] = "high_confidence_cross_page_continuation"

    return result


def build_logical_paragraphs(
    paragraph_result: dict[str, Any],
    confirmed_edges: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """
    保留页内重建得到的物理段落。

    这里只生成独立 logical paragraph view。
    多页 fragment 仍逐段保留，文本拼接只插入 '\\n'，
    保留跨页边界上的原始断词。
    """
    paragraphs: list[
        dict[str, Any]
    ] = []

    paragraph_by_id: dict[
        str,
        dict[str, Any]
    ] = {}

    for page in paragraph_result.get(
        "pages",
        [],
    ):
        for paragraph in page.get(
            "paragraphs",
            [],
        ):
            paragraph_id = str(
                paragraph[
                    "paragraph_id"
                ]
            )

            copied = dict(
                paragraph
            )

            paragraphs.append(
                copied
            )
            paragraph_by_id[
                paragraph_id
            ] = copied

    outgoing = {
        str(edge["from_paragraph_id"]):
            str(edge["to_paragraph_id"])
        for edge in confirmed_edges
    }

    incoming = {
        str(edge["to_paragraph_id"]):
            str(edge["from_paragraph_id"])
        for edge in confirmed_edges
    }

    edge_by_pair = {
        (
            str(edge["from_paragraph_id"]),
            str(edge["to_paragraph_id"]),
        ):
            edge
        for edge in confirmed_edges
    }

    logical: list[
        dict[str, Any]
    ] = []

    visited: set[str] = set()

    for paragraph in paragraphs:
        start_id = str(
            paragraph[
                "paragraph_id"
            ]
        )

        if (
            start_id in visited
            or start_id in incoming
        ):
            continue

        chain: list[
            dict[str, Any]
        ] = []

        edge_ids: list[str] = []

        current_id = start_id

        while (
            current_id
            and current_id
            not in visited
            and current_id
            in paragraph_by_id
        ):
            current = paragraph_by_id[
                current_id
            ]

            chain.append(
                current
            )
            visited.add(
                current_id
            )

            next_id = outgoing.get(
                current_id
            )

            if not next_id:
                break

            edge = edge_by_pair.get(
                (
                    current_id,
                    next_id,
                )
            )

            if edge is not None:
                edge_ids.append(
                    str(
                        edge[
                            "edge_id"
                        ]
                    )
                )

            current_id = next_id

        logical_id = (
            f"lp{len(logical) + 1:06d}"
        )

        fragments = [
            {
                "page_number":
                    int(
                        item[
                            "page_number"
                        ]
                    ),
                "paragraph_id":
                    item[
                        "paragraph_id"
                    ],
                "text_with_linebreaks":
                    item.get(
                        "text_with_linebreaks",
                        "",
                    ),
                "source_kinds":
                    item.get(
                        "source_kinds",
                        [],
                    ),
                # v0.6.6：把 physical paragraph 的几何继续带到 logical view。
                # 规范化文本流 需要它把 image/vector/table 插回正文原始阅读位置。
                "bbox":
                    item.get(
                        "bbox"
                    ),
                "source_reading_orders":
                    item.get(
                        "source_reading_orders",
                        [],
                    ),
                "source_block_ids":
                    item.get(
                        "source_block_ids",
                        [],
                    ),
                "source_word_indices":
                    item.get(
                        "source_word_indices",
                        [],
                    ),
                "is_geometric_heading":
                    bool(
                        item.get(
                            "is_geometric_heading",
                            False,
                        )
                    ),
            }
            for item in chain
        ]

        logical.append(
            {
                "logical_paragraph_id":
                    logical_id,
                "status":
                    (
                        "cross_page_merged"
                        if len(chain) > 1
                        else "single"
                    ),
                "fragment_count":
                    len(chain),
                "source_pages":
                    [
                        item[
                            "page_number"
                        ]
                        for item in fragments
                    ],
                "source_paragraph_ids":
                    [
                        item[
                            "paragraph_id"
                        ]
                        for item in fragments
                    ],
                "edge_ids":
                    edge_ids,
                "flow_role":
                    chain[0].get(
                        "flow_role"
                    )
                    if chain
                    else None,
                "column_role":
                    chain[0].get(
                        "column_role"
                    )
                    if chain
                    else None,
                "fragments":
                    fragments,

                # 仅逻辑拼接；跨页边界保留为换行。
                # 把原始断词和连字符保留在逻辑段落中。
                "text_with_page_boundaries":
                    "\n".join(
                        item[
                            "text_with_linebreaks"
                        ]
                        for item in fragments
                    ),
                "page_boundary_join_mode":
                    "preserve_newline",
                "word_break_repair_completed":
                    False,
            }
        )

    # 防御：理论上不会出现有 incoming 但起点没被遍历的 cycle；
    # 若出现，也不能静默丢 paragraph。
    for paragraph in paragraphs:
        paragraph_id = str(
            paragraph[
                "paragraph_id"
            ]
        )

        if paragraph_id in visited:
            continue

        logical.append(
            {
                "logical_paragraph_id":
                    f"lp{len(logical) + 1:06d}",
                "status":
                    "single",
                "fragment_count":
                    1,
                "source_pages":
                    [
                        paragraph[
                            "page_number"
                        ]
                    ],
                "source_paragraph_ids":
                    [
                        paragraph_id
                    ],
                "edge_ids":
                    [],
                "flow_role":
                    paragraph.get(
                        "flow_role"
                    ),
                "column_role":
                    paragraph.get(
                        "column_role"
                    ),
                "fragments":
                    [
                        {
                            "page_number":
                                paragraph[
                                    "page_number"
                                ],
                            "paragraph_id":
                                paragraph_id,
                            "text_with_linebreaks":
                                paragraph.get(
                                    "text_with_linebreaks",
                                    "",
                                ),
                            "source_kinds":
                                paragraph.get(
                                    "source_kinds",
                                    [],
                                ),
                            "bbox":
                                paragraph.get(
                                    "bbox"
                                ),
                            "source_reading_orders":
                                paragraph.get(
                                    "source_reading_orders",
                                    [],
                                ),
                            "source_block_ids":
                                paragraph.get(
                                    "source_block_ids",
                                    [],
                                ),
                            "source_word_indices":
                                paragraph.get(
                                    "source_word_indices",
                                    [],
                                ),
                            "is_geometric_heading":
                                bool(
                                    paragraph.get(
                                        "is_geometric_heading",
                                        False,
                                    )
                                ),
                        }
                    ],
                "text_with_page_boundaries":
                    paragraph.get(
                        "text_with_linebreaks",
                        "",
                    ),
                "page_boundary_join_mode":
                    "none",
                "word_break_repair_completed":
                    False,
            }
        )

        visited.add(
            paragraph_id
        )

    return logical


def build_cross_page_paragraph_result(
    snapshot_pages: dict[int, dict[str, Any]],
    reading_result: dict[str, Any],
    paragraph_result: dict[str, Any],
) -> dict[str, Any]:
    """检查相邻页边界并生成带来源关系的逻辑段落。"""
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

    page_numbers = sorted(
        paragraph_pages
    )

    boundary_candidates: list[
        dict[str, Any]
    ] = []

    skip_reason_counts: dict[
        str,
        int,
    ] = defaultdict(int)

    evaluated_boundary_count = 0

    for prev_page_number in page_numbers:
        next_page_number = (
            prev_page_number + 1
        )

        if (
            next_page_number
            not in paragraph_pages
        ):
            continue

        evaluated_boundary_count += 1

        prev_page = paragraph_pages[
            prev_page_number
        ]
        next_page = paragraph_pages[
            next_page_number
        ]

        prev_reading = reading_pages.get(
            prev_page_number,
            {},
        )
        next_reading = reading_pages.get(
            next_page_number,
            {},
        )

        prev_section = structure_value(
            prev_reading,
            "section_id",
        )
        next_section = structure_value(
            next_reading,
            "section_id",
        )

        prev_zone = structure_value(
            prev_reading,
            "zone_type",
        )
        next_zone = structure_value(
            next_reading,
            "zone_type",
        )

        # candidate generation 本身也保守：
        # 只有同 section + 同 allowed zone 才值得进入详细 boundary audit。
        if (
            not prev_section
            or prev_section
            != next_section
        ):
            skip_reason_counts[
                "section_mismatch_or_missing"
            ] += 1
            continue

        if (
            prev_zone
            != next_zone
            or prev_zone
            not in CROSS_PAGE_ALLOWED_ZONE_TYPES
        ):
            skip_reason_counts[
                "zone_not_allowed"
            ] += 1
            continue

        evaluation = (
            evaluate_boundary(
                prev_page,
                next_page,
                prev_reading,
                next_reading,
                snapshot_pages.get(
                    prev_page_number,
                    {},
                ),
                snapshot_pages.get(
                    next_page_number,
                    {},
                ),
            )
        )

        boundary_candidates.append(
            evaluation
        )

    confirmed_edges = [
        item
        for item in boundary_candidates
        if item.get(
            "decision"
        )
        == "confirmed"
    ]

    rejected_candidates = [
        item
        for item in boundary_candidates
        if item.get(
            "decision"
        )
        == "rejected"
    ]

    rejection_reason_counts: dict[
        str,
        int,
    ] = defaultdict(int)

    for item in rejected_candidates:
        rejection_reason_counts[
            str(
                item.get(
                    "reason"
                )
                or "unknown"
            )
        ] += 1

    logical_paragraphs = (
        build_logical_paragraphs(
            paragraph_result,
            confirmed_edges,
        )
    )

    merged_groups = [
        item
        for item in logical_paragraphs
        if item.get(
            "status"
        )
        == "cross_page_merged"
    ]

    physical_paragraph_count = int(
        paragraph_result.get(
            "paragraph_count",
            0,
        )
        or 0
    )

    return {
        "stage":
            "6.4",
        "version":
            CROSS_PAGE_VERSION,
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
        "evaluated_adjacent_boundary_count":
            evaluated_boundary_count,
        "candidate_boundary_count":
            len(
                boundary_candidates
            ),
        "confirmed_boundary_count":
            len(
                confirmed_edges
            ),
        "rejected_candidate_count":
            len(
                rejected_candidates
            ),
        "skip_reason_counts":
            dict(
                skip_reason_counts
            ),
        "rejection_reason_counts":
            dict(
                rejection_reason_counts
            ),
        "physical_paragraph_count":
            physical_paragraph_count,
        "logical_paragraph_count":
            len(
                logical_paragraphs
            ),
        "merged_logical_paragraph_count":
            len(
                merged_groups
            ),
        "merged_fragment_count":
            sum(
                int(
                    item.get(
                        "fragment_count",
                        0,
                    )
                )
                for item in merged_groups
            ),
        "boundary_candidates":
            boundary_candidates,
        "confirmed_edges":
            confirmed_edges,
        "logical_paragraphs":
            logical_paragraphs,

        # 关键审计语义：
        # 物理段落仍保留供审计。
        "physical_paragraphs_modified":
            False,
        "cross_page_merge_completed":
            True,
        "word_break_repair_completed":
            False,
        "quality_gate_completed":
            False,
        "stage_status": {
            "algorithm_baseline":
                CROSS_PAGE_VERSION,
            "sealed":
                True,
            "scope":
                "high_confidence_ordinary_cross_page_paragraph_continuation",
            "precision_policy":
                "prefer_false_negative_over_false_positive",
            "geometric_heading_policy":
                "not_a_hard_gate_at_page_boundary",
            "paragraph_length_policy":
                "diagnostic_only_not_a_hard_gate",
            "allowed_zone_types":
                sorted(
                    CROSS_PAGE_ALLOWED_ZONE_TYPES
                ),
            "excluded_sources": [
                "layout_container_ordered_text",
                "data_table",
                "image",
                "vector",
                "multi_column",
                "partial_page",
            ],
        },
    }
