"""原生记录的物理页和边界框查询。"""

from __future__ import annotations

from math import isfinite
from typing import Any, Mapping


def finite_bbox(bbox: object) -> tuple[float, float, float, float] | None:
    if not isinstance(bbox, dict):
        return None
    try:
        x0, top, x1, bottom = (float(bbox[key]) for key in ("x0", "top", "x1", "bottom"))
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    coordinates = (x0, top, x1, bottom)
    return coordinates if all(map(isfinite, coordinates)) else None


def bbox_area(b: dict[str, Any] | None) -> float:
    if not isinstance(b, dict):
        return 0.0
    try:
        return max(0.0, float(b["x1"]) - float(b["x0"])) * max(0.0, float(b["bottom"]) - float(b["top"]))
    except (KeyError, TypeError, ValueError, OverflowError):
        return 0.0


def bbox_intersection_area(a: dict[str, Any] | None, b: dict[str, Any] | None) -> float:
    if not isinstance(a, dict) or not isinstance(b, dict):
        return 0.0
    try:
        x0 = max(float(a["x0"]), float(b["x0"]))
        y0 = max(float(a["top"]), float(b["top"]))
        x1 = min(float(a["x1"]), float(b["x1"]))
        y1 = min(float(a["bottom"]), float(b["bottom"]))
    except (KeyError, TypeError, ValueError, OverflowError):
        return 0.0
    return max(0.0, x1 - x0) * max(0.0, y1 - y0)


def _bbox_contains(outer: dict[str, Any] | None, inner: dict[str, Any] | None) -> bool:
    if not isinstance(outer, dict) or not isinstance(inner, dict):
        return False
    keys = ("x0", "top", "x1", "bottom")
    try:
        x0, top, x1, bottom = (float(inner[key]) for key in keys)
        outer_x0, outer_top, outer_x1, outer_bottom = (float(outer[key]) for key in keys)
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
    return (
        all(isfinite(value) for value in (x0, top, x1, bottom, outer_x0, outer_top, outer_x1, outer_bottom))
        and outer_x0 <= x0 < x1 <= outer_x1
        and outer_top <= top < bottom <= outer_bottom
    )


def bbox_close(a: dict[str, Any] | None, b: dict[str, Any] | None, tol: float = 2.0) -> bool:
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    try:
        return all(abs(float(a[k]) - float(b[k])) <= tol for k in ("x0", "top", "x1", "bottom"))
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def record_pages(record: Mapping[str, Any]) -> list[int]:
    pages = record.get("source_pages")
    if isinstance(pages, list):
        physical_pages = sorted({page for value in pages if (page := _page_number(value)) is not None})
        if physical_pages:
            return physical_pages
    page = _page_number(record.get("source_page"))
    return [page] if page is not None else []


def _page_number(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def record_bbox_on_page(record: dict[str, Any], page_number: int) -> dict[str, Any] | None:
    # 跨页段落优先使用各页片段的几何位置。
    frags = record.get("source_fragment_geometry")
    if isinstance(frags, list):
        for f in frags:
            if isinstance(f, dict) and _page_number(f.get("page_number")) == page_number and isinstance(f.get("bbox"), dict):
                return f["bbox"]
    if record_pages(record) == [page_number] and isinstance(record.get("bbox"), dict):
        return record["bbox"]
    return None


def record_is_contained_on_page(
    record: dict[str, Any], page_number: int, crop: dict[str, Any] | None,
) -> bool:
    """只有原生记录的所有片段都在同一页且完整落入裁剪框，才允许替换。"""
    if record_pages(record) != [page_number]:
        return False
    fragments = record.get("source_fragment_geometry")
    if isinstance(fragments, list) and fragments:
        return all(
            isinstance(fragment, dict)
            and _page_number(fragment.get("page_number")) == page_number
            and _bbox_contains(crop, fragment.get("bbox"))
            for fragment in fragments
        )
    return _bbox_contains(crop, record.get("bbox"))
