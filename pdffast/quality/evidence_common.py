"""证据账本共用的状态、边界框与文本字段读取。"""

from __future__ import annotations

import math
from typing import Any, Iterable


ACCOUNTED_TEXT = "ACCOUNTED_TEXT"
ACCOUNTED_TABLE = "ACCOUNTED_TABLE"
ACCOUNTED_NOISE = "ACCOUNTED_NOISE"
ACCOUNTED_FINAL_FLOW = "ACCOUNTED_FINAL_FLOW"
UNACCOUNTED_NATIVE = "UNACCOUNTED_NATIVE"
NON_TEXT_UNASSESSED = "NON_TEXT_UNASSESSED"
UNACCOUNTED_TABLE_REGION = "UNACCOUNTED_TABLE_REGION"
QUARANTINED_STRUCTURE_EVIDENCE = "QUARANTINED_STRUCTURE_EVIDENCE"


def normalize_bbox(value: Any) -> dict[str, float] | None:
    if isinstance(value, dict):
        try:
            bbox = {
                "x0": float(value["x0"]),
                "top": float(value["top"]),
                "x1": float(value["x1"]),
                "bottom": float(value["bottom"]),
            }
        except (KeyError, TypeError, ValueError):
            return None
    elif isinstance(value, (list, tuple)) and len(value) >= 4:
        try:
            bbox = {
                "x0": float(value[0]),
                "top": float(value[1]),
                "x1": float(value[2]),
                "bottom": float(value[3]),
            }
        except (TypeError, ValueError):
            return None
    else:
        return None

    if not all(math.isfinite(v) for v in bbox.values()):
        return None
    if bbox["x1"] <= bbox["x0"] or bbox["bottom"] <= bbox["top"]:
        return None
    return bbox


def bbox_area(bbox: dict[str, float] | None) -> float:
    if bbox is None:
        return 0.0
    return max(0.0, bbox["x1"] - bbox["x0"]) * max(0.0, bbox["bottom"] - bbox["top"])


def bbox_intersection_area(a: dict[str, float] | None, b: dict[str, float] | None) -> float:
    if a is None or b is None:
        return 0.0
    x0 = max(a["x0"], b["x0"])
    top = max(a["top"], b["top"])
    x1 = min(a["x1"], b["x1"])
    bottom = min(a["bottom"], b["bottom"])
    if x1 <= x0 or bottom <= top:
        return 0.0
    return (x1 - x0) * (bottom - top)


def bbox_overlap_coverage(inner: dict[str, float] | None, outer: dict[str, float] | None) -> float:
    area = bbox_area(inner)
    if area <= 0:
        return 0.0
    return bbox_intersection_area(inner, outer) / area


def bbox_center_inside(inner: dict[str, float] | None, outer: dict[str, float] | None, tol: float = 1.0) -> bool:
    if inner is None or outer is None:
        return False
    cx = (inner["x0"] + inner["x1"]) / 2.0
    cy = (inner["top"] + inner["bottom"]) / 2.0
    return (
        outer["x0"] - tol <= cx <= outer["x1"] + tol
        and outer["top"] - tol <= cy <= outer["bottom"] + tol
    )


def bbox_matches(inner: dict[str, float] | None, outer: dict[str, float] | None, min_coverage: float = 0.55) -> bool:
    return bbox_center_inside(inner, outer) or bbox_overlap_coverage(inner, outer) >= min_coverage


def bbox_union(values: Iterable[dict[str, float] | None]) -> dict[str, float] | None:
    items = [item for item in values if item is not None]
    if not items:
        return None
    return {
        "x0": min(item["x0"] for item in items),
        "top": min(item["top"] for item in items),
        "x1": max(item["x1"] for item in items),
        "bottom": max(item["bottom"] for item in items),
    }


def word_bbox(word: dict[str, Any]) -> dict[str, float] | None:
    return normalize_bbox(word)


def clean_text(value: Any) -> str:
    return " ".join(str(value or "").split())


def extract_any_bbox(item: dict[str, Any]) -> dict[str, float] | None:
    for key in ("bbox", "source_bbox", "page_bbox", "original_bbox"):
        bbox = normalize_bbox(item.get(key))
        if bbox is not None:
            return bbox
    return None
