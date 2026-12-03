"""聚合页面快照中的词，恢复视觉行并提供段落边界所需的文本和几何证据。"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from .shared import (
    clean_text,
    median_number,
)


# 同一行的 y-center 容差：
# 最终取 max(固定值, word_height * ratio)。
PARAGRAPH_LINE_Y_TOLERANCE = 2.5
PARAGRAPH_LINE_Y_HEIGHT_RATIO = 0.42

# v0.3.14：行聚合除了 center_y，还要求垂直区间本身一致。
# 旧逻辑仅凭 center_y 会在异常高 bbox / 跨行 word 出现时，
# 把不同物理行误并成同一 line，随后造成正文语序重排。
PARAGRAPH_LINE_MIN_VERTICAL_OVERLAP_RATIO = 0.55
PARAGRAPH_LINE_EDGE_TOL_HEIGHT_RATIO = 0.45
PARAGRAPH_LINE_TALL_WORD_RATIO = 1.80
PARAGRAPH_LINE_TALL_EDGE_TOL_HEIGHT_RATIO = 0.30


LAYOUT_PARAGRAPH_HEADING_MAX_CHARS = 100


def paragraph_bbox_area(
    bbox: dict[str, Any],
) -> float:
    return max(
        0.0,
        float(bbox["x1"])
        - float(bbox["x0"]),
    ) * max(
        0.0,
        float(bbox["bottom"])
        - float(bbox["top"]),
    )


def paragraph_bbox_center(
    bbox: dict[str, Any],
) -> tuple[float, float]:
    return (
        (
            float(bbox["x0"])
            + float(bbox["x1"])
        ) / 2.0,
        (
            float(bbox["top"])
            + float(bbox["bottom"])
        ) / 2.0,
    )


def get_word_bbox(
    word: dict[str, Any],
) -> dict[str, float] | None:
    try:
        x0 = float(word["x0"])
        x1 = float(word["x1"])
        top = float(word["top"])
        bottom = float(word["bottom"])
    except (
        KeyError,
        TypeError,
        ValueError,
    ):
        return None

    if (
        x1 <= x0
        or bottom <= top
    ):
        return None

    return {
        "x0": x0,
        "top": top,
        "x1": x1,
        "bottom": bottom,
    }


def paragraph_bbox_intersection_area(
    a: dict[str, Any],
    b: dict[str, Any],
) -> float:
    x0 = max(
        float(a["x0"]),
        float(b["x0"]),
    )
    x1 = min(
        float(a["x1"]),
        float(b["x1"]),
    )
    top = max(
        float(a["top"]),
        float(b["top"]),
    )
    bottom = min(
        float(a["bottom"]),
        float(b["bottom"]),
    )

    if (
        x1 <= x0
        or bottom <= top
    ):
        return 0.0

    return (
        (x1 - x0)
        * (bottom - top)
    )


def is_word_center_inside(
    inner_bbox: dict[str, Any],
    outer_bbox: dict[str, Any],
    tolerance: float = 0.0,
) -> bool:
    center_x, center_y = (
        paragraph_bbox_center(
            inner_bbox
        )
    )

    return (
        float(outer_bbox["x0"])
        - tolerance
        <= center_x
        <= float(outer_bbox["x1"])
        + tolerance
        and float(outer_bbox["top"])
        - tolerance
        <= center_y
        <= float(outer_bbox["bottom"])
        + tolerance
    )


def paragraph_bbox_union(
    bboxes: list[dict[str, Any]],
) -> dict[str, float] | None:
    if not bboxes:
        return None

    return {
        "x0": min(
            float(bbox["x0"])
            for bbox in bboxes
        ),
        "top": min(
            float(bbox["top"])
            for bbox in bboxes
        ),
        "x1": max(
            float(bbox["x1"])
            for bbox in bboxes
        ),
        "bottom": max(
            float(bbox["bottom"])
            for bbox in bboxes
        ),
    }


def is_cjk_char(
    char: str,
) -> bool:
    if not char:
        return False

    code = ord(char[0])

    return (
        0x3400 <= code <= 0x4DBF
        or 0x4E00 <= code <= 0x9FFF
        or 0xF900 <= code <= 0xFAFF
        or 0x3040 <= code <= 0x30FF
        or 0xAC00 <= code <= 0xD7AF
    )


def join_words(
    words: list[dict[str, Any]],
) -> str:
    """
    只做最小的行内 word 拼接。

    - 以页面快照的词作为最小单元；
    - 英文/数字词之间默认保留空格；
    - 紧邻 CJK token 可不插空格；
    - 不在这里修复断词、连字符、错误缺空格。
    """
    if not words:
        return ""

    ordered = sorted(
        words,
        key=lambda item: (
            float(item["x0"]),
            float(item["top"]),
        ),
    )

    parts: list[str] = []
    previous: dict[str, Any] | None = None

    for word in ordered:
        value = clean_text(
            word.get(
                "text",
                "",
            )
        )

        if not value:
            continue

        if previous is None:
            parts.append(value)
            previous = word
            continue

        previous_text = clean_text(
            previous.get(
                "text",
                "",
            )
        )

        gap = (
            float(word["x0"])
            - float(previous["x1"])
        )

        previous_height = max(
            1.0,
            float(previous["bottom"])
            - float(previous["top"]),
        )

        current_height = max(
            1.0,
            float(word["bottom"])
            - float(word["top"]),
        )

        height_ref = (
            previous_height
            + current_height
        ) / 2.0

        no_space = (
            gap
            <= max(
                0.8,
                0.10 * height_ref,
            )
            or (
                previous_text
                and value
                and is_cjk_char(
                    previous_text[-1]
                )
                and is_cjk_char(
                    value[0]
                )
                and gap
                <= 0.75
                * height_ref
            )
        )

        if not no_space:
            parts.append(" ")

        parts.append(value)
        previous = word

    return "".join(parts)


def normalize_preserved_line(
    value: Any,
) -> str:
    """
    NFKC + 单行空白归一化。

    与 clean_text 不同，这个函数只处理“单行”，
    不会把一个 cell 的多个原始换行压成一行。
    """
    if value is None:
        return ""

    normalized = unicodedata.normalize(
        "NFKC",
        str(value),
    )

    return re.sub(
        r"[ \t\f\v]+",
        " ",
        normalized,
    ).strip()


def layout_match_text(
    value: Any,
) -> str:
    normalized = unicodedata.normalize(
        "NFKC",
        str(
            value
            if value is not None
            else ""
        ),
    ).lower()

    # 只去空白。标点保留给 SequenceMatcher 自己容错，
    # 避免过度归一化导致短文本误匹配。
    return re.sub(
        r"\s+",
        "",
        normalized,
    )


def layout_is_enumeration_line(
    value: Any,
) -> bool:
    text = normalize_preserved_line(
        value
    )

    if not text:
        return False

    return bool(
        re.match(
            r"^(?:"
            r"[（(]\s*\d{1,3}\s*[）)]"
            r"|"
            r"(?:\d{1,3}|[一二三四五六七八九十百]+)\s*[.．、]"
            r")",
            text,
        )
    )


def layout_is_heading_like_line(
    value: Any,
) -> bool:
    text = normalize_preserved_line(
        value
    )

    if not text:
        return False

    if (
        len(text)
        > LAYOUT_PARAGRAPH_HEADING_MAX_CHARS
    ):
        return False

    # 枚举项即使内部带冒号，也优先按 list item 处理。
    if layout_is_enumeration_line(
        text
    ):
        return False

    return text.endswith(
        (
            ":",
            "：",
        )
    )


def group_words_into_visual_lines(
    words: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """
    把页面快照中的词聚合成视觉行。

    v0.3.14 regression fix：
    旧实现只比较 word center_y 与 line center_y。若某个 raw word 的 bbox
    异常偏高/跨越多条物理行，它的 center_y 可能恰好落到另一条正文行附近，
    从而把不同物理行吸进同一个 line，最终改变正文顺序。

    新规则仍然不做语义判断，只增加几何一致性：
    - center_y 接近只是必要条件之一；
    - 同行还必须有足够 vertical overlap，或 top/bottom 边界同时接近；
    - 对高度显著异常的 word 使用更严格的边界一致性；
    - 不删除任何 word，不按具体页面/字符串写补丁。
    """
    if not words:
        return []

    prepared: list[dict[str, Any]] = []
    heights: list[float] = []

    for word in words:
        bbox = get_word_bbox(word)
        if bbox is None:
            continue

        center_x, center_y = paragraph_bbox_center(bbox)
        height = max(1.0, bbox["bottom"] - bbox["top"])
        heights.append(height)
        prepared.append(
            {
                "word": word,
                "bbox": bbox,
                "center_x": center_x,
                "center_y": center_y,
                "height": height,
            }
        )

    if not prepared:
        return []

    median_height = median_number(heights) or 8.0
    y_tolerance = max(
        PARAGRAPH_LINE_Y_TOLERANCE,
        median_height * PARAGRAPH_LINE_Y_HEIGHT_RATIO,
    )

    prepared.sort(
        key=lambda item: (
            item["center_y"],
            item["bbox"]["top"],
            item["bbox"]["x0"],
        )
    )

    line_groups: list[list[dict[str, Any]]] = []

    def group_stats(group: list[dict[str, Any]]) -> dict[str, float]:
        normal = [
            item
            for item in group
            if item["height"] <= median_height * PARAGRAPH_LINE_TALL_WORD_RATIO
        ]
        basis = normal or group
        return {
            "center": median_number([item["center_y"] for item in basis]) or 0.0,
            "top": median_number([item["bbox"]["top"] for item in basis]) or 0.0,
            "bottom": median_number([item["bbox"]["bottom"] for item in basis]) or 0.0,
            "height": median_number([item["height"] for item in basis]) or median_height,
        }

    def compatible(item: dict[str, Any], group: list[dict[str, Any]]) -> tuple[bool, float]:
        stats = group_stats(group)
        center_delta = abs(item["center_y"] - stats["center"])
        if center_delta > y_tolerance:
            return False, center_delta

        item_bbox = item["bbox"]
        ref_bbox = {
            "x0": 0.0,
            "x1": 1.0,
            "top": stats["top"],
            "bottom": stats["bottom"],
        }
        overlap = max(
            0.0,
            min(item_bbox["bottom"], ref_bbox["bottom"])
            - max(item_bbox["top"], ref_bbox["top"]),
        )
        overlap_ref = max(1.0, min(item["height"], stats["height"]))
        overlap_ratio = overlap / overlap_ref

        top_delta = abs(item_bbox["top"] - stats["top"])
        bottom_delta = abs(item_bbox["bottom"] - stats["bottom"])
        normal_edge_tol = median_height * PARAGRAPH_LINE_EDGE_TOL_HEIGHT_RATIO
        edge_aligned = (
            top_delta <= normal_edge_tol
            and bottom_delta <= normal_edge_tol
        )

        is_tall = item["height"] > median_height * PARAGRAPH_LINE_TALL_WORD_RATIO
        if is_tall:
            # 异常高 bbox 不能仅凭中心接近吸附到正常正文行。
            tall_tol = median_height * PARAGRAPH_LINE_TALL_EDGE_TOL_HEIGHT_RATIO
            strong_edge_alignment = (
                top_delta <= tall_tol
                and bottom_delta <= tall_tol
            )
            return (
                overlap_ratio >= 0.90 and strong_edge_alignment,
                center_delta,
            )

        return (
            overlap_ratio >= PARAGRAPH_LINE_MIN_VERTICAL_OVERLAP_RATIO
            or edge_aligned,
            center_delta,
        )

    for item in prepared:
        best_index: int | None = None
        best_delta: float | None = None

        for index, group in enumerate(line_groups):
            ok, delta = compatible(item, group)
            if not ok:
                continue
            if best_delta is None or delta < best_delta:
                best_index = index
                best_delta = delta

        if best_index is None:
            line_groups.append([item])
        else:
            line_groups[best_index].append(item)

    lines: list[dict[str, Any]] = []

    for group in line_groups:
        group.sort(
            key=lambda item: (
                item["bbox"]["x0"],
                item["center_y"],
            )
        )

        group_words = [item["word"] for item in group]
        line_bbox = paragraph_bbox_union([item["bbox"] for item in group])
        if line_bbox is None:
            continue

        line_text = join_words(group_words)
        if not line_text:
            continue

        line_heights = [item["height"] for item in group]
        lines.append(
            {
                "text": line_text,
                "bbox": line_bbox,
                "word_count": len(group_words),
                "char_count": len(line_text),
                "median_word_height": round(
                    median_number(line_heights) or median_height,
                    4,
                ),
                "source_word_indices": [
                    int(word.get("_stage63_word_index", -1))
                    for word in group_words
                ],
                "_stage63_words": [
                    {
                        "text": clean_text(item["word"].get("text")),
                        "bbox": dict(item["bbox"]),
                        "x0": float(item["bbox"]["x0"]),
                        "top": float(item["bbox"]["top"]),
                        "x1": float(item["bbox"]["x1"]),
                        "bottom": float(item["bbox"]["bottom"]),
                        "source_word_index": int(
                            item["word"].get("_stage63_word_index", -1)
                        ),
                        "height": float(item["height"]),
                    }
                    for item in group
                ],
            }
        )

    lines.sort(
        key=lambda item: (
            float(item["bbox"]["top"]),
            float(item["bbox"]["x0"]),
        )
    )

    return lines
