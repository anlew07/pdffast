"""图示 OCR 的空间布局、候选摘要和机器编码显示规则。"""

from __future__ import annotations

import re
from typing import Any

from pdffast.canonical.records import finite_bbox

from .markdown import clean_markdown_text

_MACHINE_CODE_SUPPRESSION_MARKER = "【机器编码候选抑制开始"


def spatial_text_items(canonical: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(canonical, dict):
        return []
    obj = canonical.get("spatial_text")
    if not isinstance(obj, dict) or str(obj.get("availability") or "") != "AVAILABLE":
        return []
    items = obj.get("items")
    if not isinstance(items, list):
        return []
    return [x for x in items if isinstance(x, dict) and str(x.get("text") or "").strip()]


def spatial_layout_diagnostics(canonical: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(canonical, dict):
        return {}
    diagnostics = canonical.get("diagnostics")
    if not isinstance(diagnostics, dict):
        return {}
    layout = diagnostics.get("spatial_layout")
    return layout if isinstance(layout, dict) else {}


def spatial_structure_risk(canonical: dict[str, Any] | None) -> str:
    return str(spatial_layout_diagnostics(canonical).get("structure_risk") or "UNKNOWN").upper()


def machine_code_diagnostics(canonical: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(canonical, dict):
        return {}
    diagnostics = canonical.get("diagnostics")
    if not isinstance(diagnostics, dict):
        return {}
    obj = diagnostics.get("machine_code")
    return obj if isinstance(obj, dict) else {}


def render_machine_code_safety_block(
    canonical: dict[str, Any] | None,
    *,
    page: Any,
    region_meta: str,
    detached_note: str | None = None,
) -> str:
    """返回面向 LLM 的机器码内容块。无适用的保护规则时返回空字符串。

    纯文本 OCR 无权在相互冲突的条码样式数字中选择结果。
    只有服务商的解码器明确验证后，
    才输出具体的机器码值。
    """
    diag = machine_code_diagnostics(canonical)
    action = str(diag.get("action") or "NONE").upper()
    if action == "NONE":
        return ""

    kind = str(diag.get("kind") or "").upper()
    if kind == "QRCODE":
        kind_label = "二维码"
    elif kind == "BARCODE":
        kind_label = "条形码"
    else:
        kind_label = "机器编码/长数字图示"

    suffix = f"｜{detached_note}" if detached_note else ""
    if action == "USE_VERIFIED_MACHINE_CODE_DECODE":
        values = []
        for value in diag.get("decoded_values") or []:
            value = str(value or "").strip()
            if value and value not in values:
                values.append(value)
        if values:
            body = "\n".join(f"解码值：{value}" for value in values[:4])
            return (
                f"【机器编码识别开始｜第{page}页{region_meta}｜类型={kind_label}{suffix}】\n"
                f"{body}\n"
                "说明：以上值来自机器编码解码器，不是从普通OCR候选中猜选。\n"
                "【机器编码识别结束】"
            )

    candidate_count = int(diag.get("long_numeric_candidate_count") or 0)
    if action == "SUPPRESS_UNVERIFIED_MACHINE_CODE_OCR":
        reason = "检测到疑似机器编码区域，但未获得可靠解码值"
    else:
        reason = "普通OCR产生多个相互冲突的长数字候选，无法可靠确定具体编码值"
    count_text = f"；OCR候选数={candidate_count}" if candidate_count else ""
    return (
        f"{_MACHINE_CODE_SUPPRESSION_MARKER}｜第{page}页{region_meta}｜类型={kind_label}｜未可靠解码{suffix}】\n"
        f"{reason}{count_text}。为避免向下游模型提供看似真实但未经验证的编号，具体OCR候选未写入LLM正文。\n"
        "原始OCR候选、坐标与置信度仍保留在结构化解析证据中。\n"
        "【机器编码候选抑制结束】"
    )


def _complex_fragment_quality(item: dict[str, Any]) -> tuple[bool, float]:
    """对密集图示进行轻量的证据质量筛选。

    评分只依据词形和 OCR 置信度，不判断语义重要性，
    也不补造缺失的标签。
    """
    text = re.sub(r"\s+", " ", str(item.get("text") or "")).strip()
    compact = re.sub(r"\s+", "", text)
    if not compact:
        return False, -10.0
    confidence = item.get("confidence")
    conf = float(confidence) if isinstance(confidence, (int, float)) else 0.75
    if conf < 0.62:
        return False, conf

    # 剔除仅含标点或单个孤立字形的片段。
    useful_chars = sum(1 for ch in compact if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")
    if useful_chars == 0:
        return False, -5.0
    if len(compact) == 1:
        return False, -2.0

    punct = sum(1 for ch in compact if not (ch.isalnum() or "\u4e00" <= ch <= "\u9fff"))
    punct_ratio = punct / max(1, len(compact))
    numeric_symbol = sum(1 for ch in compact if ch.isdigit() or ch in ".,%+-−–—σΣ×*/()[]{}:=<>")
    numeric_ratio = numeric_symbol / max(1, len(compact))
    has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in compact)
    alpha_count = sum(1 for ch in compact if ch.isalpha())

    score = conf * 2.0
    if has_cjk:
        score += 1.4
    if alpha_count >= 3:
        score += 0.8
    if 2 <= len(compact) <= 48:
        score += 0.4
    if punct_ratio >= 0.45:
        score -= 1.0
    if numeric_ratio >= 0.75:
        score -= 1.2
    if len(compact) <= 2:
        score -= 0.7

    return score >= 1.55, score


def _spatial_entries(canonical: dict[str, Any] | None) -> list[dict[str, Any]]:
    """返回位置已归一化的 OCR 文本项，仅供渲染使用。

    几何位置只用于粗略的视觉分组，
    不用于推断阅读顺序、连线、层级、因果或语义关系。
    """
    out: list[dict[str, Any]] = []
    for item in spatial_text_items(canonical):
        text = clean_markdown_text(str(item.get("text") or "")).replace("\n", " ").strip()
        if not text:
            continue
        bbox = finite_bbox(item.get("relative_bbox"))
        if bbox is None:
            continue
        x0, top, x1, bottom = bbox
        if x1 < x0:
            x0, x1 = x1, x0
        if bottom < top:
            top, bottom = bottom, top
        confidence = item.get("confidence")
        if not isinstance(confidence, (int, float)):
            confidence = None
        out.append({
            "text": text,
            "x0": x0,
            "x1": x1,
            "top": top,
            "bottom": bottom,
            "cx": x0 / 2.0 + x1 / 2.0,
            "cy": top / 2.0 + bottom / 2.0,
            "height": max(0.001, bottom - top),
            "confidence": confidence,
        })
    return out


def _group_spatial_rows(entries: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """将 OCR 边界框粗略按水平带分组，不推断关系。"""
    if not entries:
        return []
    heights = sorted(float(x.get("height") or 0.001) for x in entries)
    median_h = heights[len(heights) // 2] if heights else 0.03
    # 相对坐标按 OCR 项的联合边界框归一化。
    # 采用保守的容差，避免误合并相邻图示节点。
    row_tol = min(0.08, max(0.015, median_h * 0.75))
    ordered = sorted(entries, key=lambda x: (float(x["cy"]), float(x["x0"])))
    rows: list[list[dict[str, Any]]] = []
    centers: list[float] = []
    for item in ordered:
        cy = float(item["cy"])
        best_idx: int | None = None
        best_dist: float | None = None
        # 各行已按纵坐标排序，因此只与最近的几行比较。
        for idx in range(max(0, len(rows) - 3), len(rows)):
            dist = abs(cy - centers[idx])
            if dist <= row_tol and (best_dist is None or dist < best_dist):
                best_idx = idx
                best_dist = dist
        if best_idx is None:
            rows.append([item])
            centers.append(cy)
        else:
            rows[best_idx].append(item)
            centers[best_idx] = sum(float(x["cy"]) for x in rows[best_idx]) / len(rows[best_idx])
    for row in rows:
        row.sort(key=lambda x: (float(x["x0"]), float(x["cx"])))
    paired = sorted(zip(centers, rows), key=lambda x: x[0])
    return [row for _, row in paired]


def _dedupe_text_items(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for item in entries:
        key = re.sub(r"\s+", "", str(item.get("text") or ""))
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def spatial_render_strategy(canonical: dict[str, Any] | None) -> str:
    """选择面向 LLM 的呈现方式，同时在内部保留完整的边界框证据。"""
    entries = _spatial_entries(canonical)
    if not entries:
        return "FLAT_TEXT"
    risk = spatial_structure_risk(canonical)
    diag = spatial_layout_diagnostics(canonical)
    n = len(entries)
    try:
        row_count = int(diag.get("row_count") or 0)
    except Exception:
        row_count = 0
    try:
        numeric_ratio = float(diag.get("numeric_symbol_heavy_ratio") or 0.0)
    except Exception:
        numeric_ratio = 0.0

    # LOW 风险区域保留为普通 OCR 文本。MEDIUM 风险区域和
    # 可控的 HIGH 风险区域只保留粗略的水平方向布局。
    if risk in {"LOW", "UNKNOWN"} and n < 8:
        return "FLAT_TEXT"

    # 逐项呈现密集网络图或图表的 OCR 边界框可能使 LLM 上下文过长。
    # 规范 JSON 保留完整证据，
    # Markdown 只展示按位置抽取的有限样本。
    if (
        n >= 24
        or (risk == "HIGH" and row_count >= 12 and n >= 16)
        or (risk == "HIGH" and numeric_ratio >= 0.45 and n >= 10)
    ):
        return "COMPLEX_COMPACT"

    return "COARSE_2D_ROWS"


def render_coarse_spatial_rows(canonical: dict[str, Any] | None) -> str:
    entries = _spatial_entries(canonical)
    rows = _group_spatial_rows(entries)
    if not rows:
        return ""
    lines = [
        "说明：以下仅按OCR文字框的近似水平位置做粗粒度分组；",
        "同一行中的左右排列仅表示几何位置，不表示箭头、连接关系、层级、流程或因果关系。",
    ]
    for row in rows:
        texts = [str(x.get("text") or "").strip() for x in row if str(x.get("text") or "").strip()]
        if texts:
            lines.append(" ｜ ".join(texts))
    return "\n".join(lines)


def render_complex_spatial_compact(canonical: dict[str, Any] | None, *, max_items: int = 8) -> tuple[str, bool]:
    """限制密集图示占用的上下文，同时在内部保留全部证据。

    密集图示为下游审阅提供辅助证据。OCR 片段偏少
    或可靠片段占比较低时，仅展示几个看似可信的标签
    可能给审阅带来噪声。
    此时 Markdown 隐藏这些片段，
    规范 JSON 仍保留完整的 OCR 文本、位置和置信度。
    """
    entries = _dedupe_text_items(_spatial_entries(canonical))
    if not entries:
        return "", False
    entries.sort(key=lambda x: (float(x["cy"]), float(x["x0"])))
    total = len(entries)

    reliable_scored: list[tuple[dict[str, Any], float]] = []
    for item in entries:
        keep, score = _complex_fragment_quality(item)
        if keep:
            reliable_scored.append((item, score))
    reliable_count = len(reliable_scored)
    reliable_ratio = reliable_count / max(1, total)

    # 面向 LLM 的复杂图示保守呈现策略。
    # - 可靠片段不足时隐藏所有片段。
    # - 对于确实密集的图示，可靠片段占比过低意味着 OCR
    #   证据大多是零散片段或噪声，因此不挑出少数
    #   看似可信的标签，避免夸大可信度。
    suppress_for_quality = (
        reliable_count < 6
        or (total >= 12 and reliable_ratio < 0.45)
    )
    if suppress_for_quality:
        return (
            f"OCR检测到{total}个去重后的文字片段，轻量质量过滤后{reliable_count}个达到候选条件"
            f"（可靠候选占比约{reliable_ratio:.0%}）。\n"
            "该图示OCR结果中碎片或噪声占比较高，为避免少量看似可信的标签误导下游模型，LLM正文不展开具体片段。\n"
            "完整OCR文字、二维坐标与置信度仍保留在结构化解析证据中。"
        ), False

    # 各位置区带内只按 OCR 置信度和词形质量排序，
    # 最终按上、中、下区带展示，不判断语义重要性。
    reliable = [item for item, _ in reliable_scored]
    score_map = {id(item): score for item, score in reliable_scored}
    zones = [
        ("上部", [x for x in reliable if float(x["cy"]) < 1.0 / 3.0]),
        ("中部", [x for x in reliable if 1.0 / 3.0 <= float(x["cy"]) < 2.0 / 3.0]),
        ("下部", [x for x in reliable if float(x["cy"]) >= 2.0 / 3.0]),
    ]
    nonempty_zones = [(name, items) for name, items in zones if items]
    base = max_items // len(nonempty_zones)
    remainder = max_items % len(nonempty_zones)
    sampled: list[tuple[str, list[dict[str, Any]]]] = []
    shown = 0
    for idx, (name, items) in enumerate(nonempty_zones):
        quota = base + (1 if idx < remainder else 0)
        ranked = sorted(items, key=lambda x: (-score_map.get(id(x), 0.0), float(x["x0"])))
        picked = ranked[:quota]
        picked.sort(key=lambda x: float(x["x0"]))
        shown += len(picked)
        sampled.append((name, picked))

    lines = [
        f"OCR检测到{total}个去重后的文字片段；轻量质量过滤后保留{reliable_count}个候选，为控制上下文仅展示{shown}个。",
        "展示仅依据OCR置信度、字符完整性与二维位置，不代表语义重要性，也不表示阅读顺序、箭头、连接关系、层级、流程或因果关系。",
    ]
    for name, items in sampled:
        texts = [str(x.get("text") or "").strip() for x in items if str(x.get("text") or "").strip()]
        if texts:
            lines.append(f"{name}：" + " ｜ ".join(texts))
    omitted = max(0, total - shown)
    if omitted:
        lines.append(f"其余{omitted}个OCR片段未在LLM正文展开；完整文字、二维坐标与置信度仍保留在结构化解析证据中。")
    return "\n".join(lines), shown > 0
