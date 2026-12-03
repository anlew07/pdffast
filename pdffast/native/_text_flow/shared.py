"""
文本流结果结构、序列化版本和通用几何计算。

各处理模块共用原始证据坐标。版本常量对应现有机器产物的元数据字段。
"""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class TextFlowResult:
    """原生文本流、物理段落、逻辑段落与对应的诊断信息。"""

    noise: dict[str, Any]
    reading_order: dict[str, Any]
    paragraphs: dict[str, Any]
    cross_page_paragraphs: dict[str, Any]
    normalized_flow: dict[str, Any]


PIPELINE_VERSION = "0.6.15"
NOISE_VERSION = "0.1.2"
READING_ORDER_VERSION = "0.2.10"
PARAGRAPH_VERSION = "0.3.16"
CROSS_PAGE_VERSION = "0.1.2"
WORD_BREAK_REPAIR_STATUS = "skipped_by_design"
NORMALIZED_FLOW_VERSION = "0.3.6"

# 粗略聚行时容许的词中心纵向偏差。
LINE_Y_TOLERANCE = 3.0


def clean_text(value: Any) -> str:
    if value is None:
        return ""

    text = unicodedata.normalize(
        "NFKC",
        str(value),
    )

    return re.sub(
        r"\s+",
        " ",
        text,
    ).strip()


def finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


def normalize_bbox(
    value: Any,
) -> dict[str, float] | None:
    if not isinstance(value, dict):
        return None

    required = (
        "x0",
        "top",
        "x1",
        "bottom",
    )

    if not all(
        finite_number(value.get(key))
        for key in required
    ):
        return None

    x0 = float(value["x0"])
    top = float(value["top"])
    x1 = float(value["x1"])
    bottom = float(value["bottom"])

    if x1 <= x0 or bottom <= top:
        return None

    return {
        "x0": x0,
        "top": top,
        "x1": x1,
        "bottom": bottom,
    }


def bbox_union(
    bboxes: list[dict[str, float]],
) -> dict[str, float] | None:
    if not bboxes:
        return None

    return {
        "x0": min(
            bbox["x0"]
            for bbox in bboxes
        ),
        "top": min(
            bbox["top"]
            for bbox in bboxes
        ),
        "x1": max(
            bbox["x1"]
            for bbox in bboxes
        ),
        "bottom": max(
            bbox["bottom"]
            for bbox in bboxes
        ),
    }


def bbox_ratios(
    bbox: dict[str, float],
    width: float,
    height: float,
) -> dict[str, float]:
    center_x = (
        bbox["x0"]
        + bbox["x1"]
    ) / 2.0

    center_y = (
        bbox["top"]
        + bbox["bottom"]
    ) / 2.0

    return {
        "x_ratio": (
            center_x / width
            if width > 0
            else 0.0
        ),
        "y_ratio": (
            center_y / height
            if height > 0
            else 0.0
        ),
    }


def group_words_into_lines(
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
            <= LINE_Y_TOLERANCE
        ):
            current.append(word)
        else:
            lines.append([word])

    return lines


def bbox_intersection_area(
    first: dict[str, float],
    second: dict[str, float],
) -> float:
    width = max(
        0.0,
        min(first["x1"], second["x1"])
        - max(first["x0"], second["x0"]),
    )

    height = max(
        0.0,
        min(first["bottom"], second["bottom"])
        - max(first["top"], second["top"]),
    )

    return width * height


def point_inside_bbox(
    x: float,
    y: float,
    bbox: dict[str, float],
    tolerance: float = 0.0,
) -> bool:
    return (
        bbox["x0"] - tolerance
        <= x
        <= bbox["x1"] + tolerance
        and
        bbox["top"] - tolerance
        <= y
        <= bbox["bottom"] + tolerance
    )


def median_number(
    values: list[float],
) -> float | None:
    if not values:
        return None

    ordered = sorted(
        float(value)
        for value in values
    )

    size = len(ordered)
    middle = size // 2

    if size % 2:
        return ordered[middle]

    return (
        ordered[middle - 1]
        + ordered[middle]
    ) / 2.0


def raw_char_bbox(
    char: dict[str, Any],
) -> dict[str, float] | None:
    return normalize_bbox(
        {
            "x0": char.get("x0"),
            "top": char.get("top"),
            "x1": char.get("x1"),
            "bottom": char.get("bottom"),
        }
    )


def bbox_center(
    bbox: dict[str, float],
) -> tuple[float, float]:
    return (
        (
            bbox["x0"]
            + bbox["x1"]
        ) / 2.0,
        (
            bbox["top"]
            + bbox["bottom"]
        ) / 2.0,
    )
