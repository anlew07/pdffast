"""规范化 OCR 几何证据并诊断机器码候选。"""

from __future__ import annotations

import re
import statistics
from pathlib import Path
from typing import Any


def _bbox_from_polygon(raw_box: Any) -> tuple[list[list[float]], dict[str, float] | None]:
    polygon: list[list[float]] = []
    if isinstance(raw_box, dict):
        try:
            bbox = {
                "x0": float(raw_box["x0"]),
                "top": float(raw_box["top"]),
                "x1": float(raw_box["x1"]),
                "bottom": float(raw_box["bottom"]),
            }
            return polygon, bbox
        except Exception:
            return polygon, None
    if isinstance(raw_box, (list, tuple)):
        for point in raw_box:
            if isinstance(point, (list, tuple)) and len(point) >= 2:
                try:
                    polygon.append([float(point[0]), float(point[1])])
                except (TypeError, ValueError):
                    pass
    if not polygon:
        return [], None
    xs = [pt[0] for pt in polygon]
    ys = [pt[1] for pt in polygon]
    return polygon, {
        "x0": min(xs),
        "top": min(ys),
        "x1": max(xs),
        "bottom": max(ys),
    }


def _resolve_raw_ref(ref: str, *, result_path: Path, manifest_path: Path) -> Path | None:
    p = Path(ref)
    candidates = [p]
    if not p.is_absolute():
        candidates.extend([
            Path.cwd() / p,
            result_path.parent / p,
            manifest_path.parent / p,
        ])
    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        if candidate.exists() and candidate.is_file():
            return candidate
    return None


def _normalize_spatial_items(items: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        text = str(raw.get("text") or "").strip()
        if not text:
            continue
        polygon, bbox = _bbox_from_polygon(raw.get("polygon"))
        if bbox is None:
            _, bbox = _bbox_from_polygon(raw.get("bbox"))
        confidence = raw.get("confidence")
        if not isinstance(confidence, (int, float)):
            confidence = None
        out.append({
            "item_id": str(raw.get("item_id") or f"ocr_{len(out) + 1:03d}"),
            "text": text,
            "confidence": confidence,
            "polygon": polygon,
            "bbox": bbox,
            "provider_order": raw.get("provider_order", len(out)),
        })
    return out


def _spatial_layout_diagnostics(items: list[dict[str, Any]]) -> dict[str, Any]:
    valid = [x for x in items if isinstance(x.get("bbox"), dict)]
    if not valid:
        return {
            "item_count": len(items),
            "geometry_item_count": 0,
            "structure_risk": "UNKNOWN",
            "risk_reasons": ["NO_BOX_GEOMETRY"],
        }

    x0 = min(float(x["bbox"]["x0"]) for x in valid)
    x1 = max(float(x["bbox"]["x1"]) for x in valid)
    y0 = min(float(x["bbox"]["top"]) for x in valid)
    y1 = max(float(x["bbox"]["bottom"]) for x in valid)
    width = max(1.0, x1 - x0)
    height = max(1.0, y1 - y0)

    heights: list[float] = []
    centers_x: list[float] = []
    centers_y: list[float] = []
    short_count = 0
    numeric_symbol_heavy = 0

    for item in valid:
        b = item["bbox"]
        bx0, bx1 = float(b["x0"]), float(b["x1"])
        by0, by1 = float(b["top"]), float(b["bottom"])
        rb = {
            "x0": round((bx0 - x0) / width, 6),
            "top": round((by0 - y0) / height, 6),
            "x1": round((bx1 - x0) / width, 6),
            "bottom": round((by1 - y0) / height, 6),
        }
        item["relative_bbox"] = rb
        heights.append(max(1.0, by1 - by0))
        centers_x.append((bx0 + bx1) / 2.0)
        centers_y.append((by0 + by1) / 2.0)
        text = str(item.get("text") or "")
        compact = "".join(ch for ch in text if not ch.isspace())
        if len(compact) <= 12:
            short_count += 1
        if compact:
            numeric_symbol = sum(
                1 for ch in compact
                if ch.isdigit() or ch in ".,%+-−–—σΣ×*/()[]{}:=<>"
            )
            if numeric_symbol / len(compact) >= 0.55:
                numeric_symbol_heavy += 1

    median_h = statistics.median(heights) if heights else 1.0
    row_tol = max(2.0, median_h * 0.70)
    ordered = sorted(valid, key=lambda x: (
        (float(x["bbox"]["top"]) + float(x["bbox"]["bottom"])) / 2.0,
        float(x["bbox"]["x0"]),
    ))
    rows: list[list[dict[str, Any]]] = []
    row_centers: list[float] = []
    for item in ordered:
        b = item["bbox"]
        cy = (float(b["top"]) + float(b["bottom"])) / 2.0
        if not rows or abs(cy - row_centers[-1]) > row_tol:
            rows.append([item])
            row_centers.append(cy)
        else:
            rows[-1].append(item)
            row_centers[-1] = sum(
                (float(x["bbox"]["top"]) + float(x["bbox"]["bottom"])) / 2.0
                for x in rows[-1]
            ) / len(rows[-1])

    multi_item_rows = sum(1 for row in rows if len(row) >= 2)
    n = len(valid)
    short_ratio = short_count / n if n else 0.0
    numeric_ratio = numeric_symbol_heavy / n if n else 0.0
    x_spread = (max(centers_x) - min(centers_x)) / width if len(centers_x) >= 2 else 0.0
    multi_row_ratio = multi_item_rows / len(rows) if rows else 0.0

    reasons: list[str] = []
    high = False
    if n >= 6 and short_ratio >= 0.65 and len(rows) >= 3 and x_spread >= 0.35 and multi_row_ratio >= 0.20:
        high = True
        reasons.append("MANY_SHORT_LABELS_SPREAD_IN_2D")
    if n >= 6 and numeric_ratio >= 0.50 and x_spread >= 0.25:
        high = True
        reasons.append("NUMERIC_SYMBOL_DENSE_2D_REGION")
    if n >= 10 and len(rows) >= 5 and x_spread >= 0.45:
        high = True
        reasons.append("DENSE_MULTIROW_MULTICOLUMN_LABELS")

    if high:
        risk = "HIGH"
    elif n >= 4 and (x_spread >= 0.35 or multi_item_rows >= 2):
        risk = "MEDIUM"
    else:
        risk = "LOW"

    return {
        "item_count": len(items),
        "geometry_item_count": n,
        "row_count": len(rows),
        "multi_item_row_count": multi_item_rows,
        "short_item_ratio": round(short_ratio, 6),
        "numeric_symbol_heavy_ratio": round(numeric_ratio, 6),
        "x_center_spread_ratio": round(x_spread, 6),
        "multi_item_row_ratio": round(multi_row_ratio, 6),
        "structure_risk": risk,
        "risk_reasons": reasons,
        "semantics": "GEOMETRY_ONLY_NO_READING_ORDER_NO_RELATIONS",
    }




def _machine_code_safety_diagnostics(
    *,
    provider_structure: dict[str, Any] | None,
    spatial_items: list[dict[str, Any]],
) -> dict[str, Any]:
    """规范化机器码证据，对仅有 OCR 的结果增加保守保护规则。

    此处只处理已有证据，不检查图像或从 OCR 候选中推断条码。
    只有执行结果明确提供机器码解码器的输出，才信任解码值。
    旧版执行产物如果有多个相互冲突的长数字候选，
    则隐藏这些候选，避免猜测标识符。
    """
    structure = provider_structure if isinstance(provider_structure, dict) else {}
    raw_probe = structure.get("machine_code")
    probe = raw_probe if isinstance(raw_probe, dict) else {}

    decoded_values = []
    for value in probe.get("decoded_values") or []:
        value = str(value or "").strip()
        if value and value not in decoded_values:
            decoded_values.append(value)

    probe_status = str(probe.get("status") or "").upper()
    probe_kind = str(probe.get("kind") or "").upper() or None

    numeric_candidates: list[str] = []
    nonempty_count = 0
    for item in spatial_items:
        text = re.sub(r"\s+", "", str(item.get("text") or ""))
        if not text:
            continue
        nonempty_count += 1
        if re.fullmatch(r"\d{8,32}", text):
            if text not in numeric_candidates:
                numeric_candidates.append(text)

    numeric_ratio = (len(numeric_candidates) / nonempty_count) if nonempty_count else 0.0
    lengths = {len(x) for x in numeric_candidates}
    conflict = (
        len(numeric_candidates) >= 2
        and nonempty_count <= 5
        and numeric_ratio >= 0.8
        and len(lengths) == 1
    )

    if probe_status == "VERIFIED_DECODE" and decoded_values:
        action = "USE_VERIFIED_MACHINE_CODE_DECODE"
        reason = "PROVIDER_DECODER_VERIFIED_VALUE"
    elif probe_status in {"DETECTED_UNDECODED", "BARCODE_LIKE"}:
        action = "SUPPRESS_UNVERIFIED_MACHINE_CODE_OCR"
        reason = probe_status
    elif conflict:
        action = "SUPPRESS_AMBIGUOUS_LONG_NUMERIC_OCR"
        reason = "MULTIPLE_CONFLICTING_LONG_NUMERIC_CANDIDATES"
    else:
        action = "NONE"
        reason = "NO_MACHINE_CODE_SAFETY_SIGNAL"

    return {
        "action": action,
        "reason": reason,
        "kind": probe_kind,
        "provider_probe_status": probe_status or None,
        "decoded_values": decoded_values,
        "long_numeric_candidate_count": len(numeric_candidates),
        # 结构化证据保留原始候选以便审阅。
        # 渲染器可按处置结果在面向 LLM 的 Markdown 中隐藏候选。
        "long_numeric_candidates": numeric_candidates,
        "nonempty_spatial_item_count": nonempty_count,
        "numeric_candidate_ratio": round(numeric_ratio, 6),
        "provider_probe": probe,
        "semantics": "SAFETY_GUARD_NO_OCR_VALUE_SELECTION",
    }
