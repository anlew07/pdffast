"""局部渲染 PDF 并提取栅格特征，为区域保留或回退提供依据。"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from pdffast._raster import PageRasterCache, render_page

from .gate_page import (
    REGION_ACTION_PAGE_OCR,
    REGION_ACTION_PRESERVE,
    REGION_LARGE,
    REGION_MEDIUM,
    REGION_SMALL,
    REGION_TINY_FRAGMENT,
    safe_float,
    safe_int,
)


# 栅格标签向回退规划器提供视觉提示。
RASTER_LOW_INFORMATION = "LOW_INFORMATION_RASTER"
RASTER_AUXILIARY_IMAGE = "AUXILIARY_CONTINUOUS_TONE_RASTER_CANDIDATE"
RASTER_CONTENT_BEARING = "CONTENT_BEARING_RASTER_CANDIDATE"
RASTER_AMBIGUOUS_CONTENT = "AMBIGUOUS_CONTENT_RASTER"
RASTER_INLINE_CLUSTER_MEMBER = "INLINE_RASTER_CONTEXT_MEMBER"
RASTER_COVERED_INLINE_CONTEXT = "COVERED_BY_INLINE_RASTER_CONTEXT"
RASTER_SKIPPED_PAGE_OCR = "SKIPPED_PAGE_OCR_ALREADY_REQUIRED"
FINAL_REGION_ACTION_FALLBACK = "REGION_FALLBACK_REQUIRED"

# 仅在连续色调特征充分时保留照片类栅格。
AUXILIARY_PHOTO_MIN_SCORE = 0.50
AUXILIARY_PHOTO_MIN_ENTROPY = 5.50
AUXILIARY_PHOTO_MAX_TEXT_SCORE = 0.35
DEFAULT_PROBE_DPI = 200
MAX_ADAPTIVE_PROBE_DPI = 360
MIN_PROBE_SHORT_SIDE_PX = 96

# 视觉特征阈值用于筛选候选。
TEXT_SCORE_THRESHOLD = 0.58
STRUCTURE_SCORE_THRESHOLD = 0.55
PHOTO_SCORE_THRESHOLD = 0.62
MIN_TEXT_ROW_BANDS = 2
MIN_STRUCTURE_LINE_RATIO = 0.008


def require_probe_dependencies() -> tuple[Any, Any]:
    """按需加载 PDF 局部渲染和图像分析依赖。"""
    try:
        import pdfplumber  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "Stage8 v0.3.2 Lightweight Probe 复用现有 pdfplumber。当前环境缺少它，请先恢复 Stage1~6 的项目依赖。"
        ) from exc
    try:
        from PIL import ImageFilter  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "Stage8 v0.3.2 Lightweight Probe 需要 Pillow（pdfplumber 常规依赖）。请检查项目依赖。"
        ) from exc
    return pdfplumber, ImageFilter


def _adaptive_probe_dpi(region_bbox: Any, base_dpi: int) -> int:
    if not isinstance(region_bbox, dict):
        return base_dpi
    w_pt = max(0.0, safe_float(region_bbox.get("x1")) - safe_float(region_bbox.get("x0")))
    h_pt = max(0.0, safe_float(region_bbox.get("bottom")) - safe_float(region_bbox.get("top")))
    short_pt = min(w_pt, h_pt) if w_pt > 0 and h_pt > 0 else 0.0
    if short_pt <= 0:
        return base_dpi
    need = math.ceil(MIN_PROBE_SHORT_SIDE_PX * 72.0 / short_pt)
    return max(base_dpi, min(MAX_ADAPTIVE_PROBE_DPI, need))


def _render_region_rgb(
    pdf_page: Any,
    manifest_page: dict[str, Any],
    region: dict[str, Any],
    base_dpi: int,
    raster_cache: PageRasterCache | None = None,
) -> tuple[Any, dict[str, Any]]:
    """通过现有 PDF 渲染器取得区域边界框内的彩色图像。"""
    page_geom = manifest_page.get("page_geometry") or {}
    manifest_w = safe_float(page_geom.get("width"))
    manifest_h = safe_float(page_geom.get("height"))
    bbox = region.get("bbox") or {}
    if manifest_w <= 0 or manifest_h <= 0 or not isinstance(bbox, dict):
        raise ValueError("region bbox/page_geometry 无效，无法做 lightweight probe。")

    # 清单坐标按 pdfplumber 约定排列，按实际页面尺寸归一化。
    sx = safe_float(getattr(pdf_page, "width", 0.0)) / manifest_w
    sy = safe_float(getattr(pdf_page, "height", 0.0)) / manifest_h
    if sx <= 0 or sy <= 0:
        raise ValueError("PDF page 尺寸无效。")

    x0 = max(0.0, safe_float(bbox.get("x0")) * sx)
    top = max(0.0, safe_float(bbox.get("top")) * sy)
    x1 = min(safe_float(getattr(pdf_page, "width", 0.0)), safe_float(bbox.get("x1")) * sx)
    bottom = min(safe_float(getattr(pdf_page, "height", 0.0)), safe_float(bbox.get("bottom")) * sy)
    if x1 <= x0 or bottom <= top:
        raise ValueError("region 映射到 PDF 后为空。")

    dpi = _adaptive_probe_dpi(bbox, base_dpi)
    clip = (x0, top, x1, bottom)
    if raster_cache is None:
        source = render_page(pdf_page.crop(clip, strict=False), dpi, antialias=True)
    else:
        source = raster_cache.crop(pdf_page, clip, dpi, antialias=True)
    image = source if source.mode == "RGB" else source.convert("RGB")

    return image, {
        "renderer": "pdfplumber_page_to_image",
        "dpi": dpi,
        "pixel_width": int(image.width),
        "pixel_height": int(image.height),
        "pdf_clip": {
            "x0": round(x0, 4),
            "top": round(top, 4),
            "x1": round(x1, 4),
            "bottom": round(bottom, 4),
        },
        "manifest_to_pdf_scale": {"x": round(sx, 6), "y": round(sy, 6)},
    }


def _run_count(flags: list[bool], max_run: int | None = None) -> int:
    count = 0
    start: int | None = None
    for idx, value in enumerate(flags + [False]):
        if value and start is None:
            start = idx
        elif not value and start is not None:
            length = idx - start
            if max_run is None or length <= max_run:
                count += 1
            start = None
    return count


def _max_true_run(flags: list[bool]) -> int:
    best = cur = 0
    for value in flags:
        if value:
            cur += 1
            best = max(best, cur)
        else:
            cur = 0
    return best


def _continuous_color_ratio(rgb: Any) -> float:
    """Estimate the area of smoothly shaded color, excluding flat fills and sharp edges."""
    sample = rgb.copy()
    sample.thumbnail((96, 96))
    width, height = sample.size
    if width < 2 or height < 2:
        return 0.0
    luminance = sample.convert("L").tobytes()
    pixels = sample.get_flattened_data() if hasattr(sample, "get_flattened_data") else sample.getdata()
    smooth = 0
    for index, color in enumerate(pixels):
        if index < width or index % width == 0 or max(color) - min(color) < 16:
            continue
        dx = abs(luminance[index] - luminance[index - 1])
        dy = abs(luminance[index] - luminance[index - width])
        if 0 < dx <= 18 and 0 < dy <= 18:
            smooth += 1
    return smooth / ((width - 1) * (height - 1))


def _panel_spans(ratios: list[float]) -> list[tuple[int, int]]:
    """用近乎全白的间隔划分子图，保留窄条以便后续否决标注和表格线。"""
    spans = []
    start = None
    for index, ink in enumerate([*ratios, 0.0]):
        if ink > 0.01:
            if start is None:
                start = index
        elif start is not None:
            spans.append((start, index))
            start = None
    return spans


def _has_graphic_edges(detail: Any) -> bool:
    """检查窄笔画、实心数据点和粗线，避免仅靠拼图的明暗分布判断。"""
    from PIL import ImageChops, ImageFilter

    # 中值滤波可突出窄笔画，但实心数据点和粗线往往保持原样。
    strokes = ImageChops.difference(detail, detail.filter(ImageFilter.MedianFilter(3)))
    if strokes.getextrema()[1] >= 96:
        return True
    # 比较像素与 3×3 邻域均值。允许零星噪点，排除集中出现的强反差
    # 和明显以锐利轮廓为主的平滑底图。
    contrast = ImageChops.difference(detail, detail.filter(ImageFilter.BoxBlur(1)))
    edges = contrast.histogram()
    tolerance = max(2, detail.width * detail.height * 0.0005)
    if sum(edges[48:]) > tolerance or sum(edges[16:]) > max(4, sum(edges[4:]) * 0.25):
        return True
    # 黑底上的黑线和白底上的白线对比度较低。只检查接近纯黑或纯白
    # 的笔画边缘，整块平坦的背景不会触发。
    ink = detail.point(lambda value: 255 if value <= 2 or value >= 253 else 0)
    return sum(contrast.histogram(ink)[10:]) > tolerance


def _grayscale_grid(
    rgb: Any, gray: Any, projection: Any, row_ratios: list[float], col_ratios: list[float],
) -> dict[str, Any] | None:
    """区分深色灰度照片拼图与带坐标、数据点或文字的多格图。"""
    rows, columns = _panel_spans(row_ratios), _panel_spans(col_ratios)
    if len(rows) < 2 or len(columns) < 2:
        return None

    from PIL import ImageChops

    red, green, blue = rgb.split()
    if any(ImageChops.difference(channel, green).getextrema()[1] >= 16 for channel in (red, blue)):
        return None

    sx, sy = gray.width / projection.width, gray.height / projection.height

    def shaded(left: int, right: int, top: int, bottom: int) -> bool:
        # 去掉白色分隔带的抗锯齿边缘。任一格信息不足，就不能确认整图。
        if min(right - left, bottom - top) < 32:
            return False
        box = (left + 2, top + 2, right - 2, bottom - 2)
        panel = projection.crop(box)
        if panel.entropy() < 3.5:
            return False
        # 每格都需要双向连续灰度变化，排除平涂、单向渐变和稀疏散点。
        pixels = panel.tobytes()
        width = panel.width
        shaded_pixels = sum(
            3 <= abs(value - pixels[i - 1]) <= 24 and 3 <= abs(value - pixels[i - width]) <= 24
            for i, value in enumerate(pixels) if i >= width and i % width
        )
        if shaded_pixels < 0.08 * (width - 1) * (panel.height - 1):
            return False
        # 回到较高分辨率检查窄的高反差笔画，避免缩略图抹掉小数字和细线。
        detail = gray.crop(tuple(round(x * scale) for x, scale in zip(box, (sx, sy, sx, sy))))
        return not _has_graphic_edges(detail)

    return {
        "rows": len(rows), "columns": len(columns),
        "all_panels_shaded": all(shaded(x0, x1, y0, y1) for y0, y1 in rows for x0, x1 in columns),
    }


def _raster_metrics(ImageFilter: Any, rgb: Any) -> dict[str, Any]:
    """使用轻量图像特征估计栅格区域的信息量。"""
    # 限制参与分析的像素数，保留粗粒度特征。
    max_side = 900
    work = rgb
    if max(work.size) > max_side:
        scale = max_side / max(work.size)
        work = work.resize((max(1, int(work.width * scale)), max(1, int(work.height * scale))))

    gray = work.convert("L")
    w, h = gray.size
    total = max(1, w * h)
    hist = gray.histogram()
    mean = sum(i * c for i, c in enumerate(hist)) / total
    var = sum(((i - mean) ** 2) * c for i, c in enumerate(hist)) / total
    gray_std = math.sqrt(max(0.0, var))

    entropy = 0.0
    for c in hist:
        if c:
            p = c / total
            entropy -= p * math.log2(p)

    foreground = sum(hist[:245]) / total
    dark = sum(hist[:180]) / total
    white = sum(hist[245:]) / total

    # 用轻量边缘滤镜计算边缘密度。
    edge_img = gray.filter(ImageFilter.FIND_EDGES)
    edge_hist = edge_img.histogram()
    edge_density = sum(edge_hist[36:]) / total

    # 投影和像素跳变统计使用更小的图像，降低循环开销。
    proj_max_side = 420
    proj = gray
    if max(proj.size) > proj_max_side:
        scale = proj_max_side / max(proj.size)
        proj = proj.resize((max(1, int(proj.width * scale)), max(1, int(proj.height * scale))))
    pw, ph = proj.size
    pix = list(proj.get_flattened_data()) if hasattr(proj, "get_flattened_data") else list(proj.getdata())
    threshold = 205

    row_ratios: list[float] = []
    row_long_line = 0
    transition_sum = 0
    transition_den = 0
    sample_step = max(1, ph // 80)
    for y in range(ph):
        row = [pix[y * pw + x] < threshold for x in range(pw)]
        ink = sum(row)
        row_ratios.append(ink / max(1, pw))
        if _max_true_run(row) >= max(6, int(pw * 0.55)):
            row_long_line += 1
        if y % sample_step == 0:
            transition_sum += sum(1 for a, b in zip(row, row[1:]) if a != b)
            transition_den += max(1, pw - 1)

    col_ratios: list[float] = []
    col_long_line = 0
    for x in range(pw):
        col = [pix[y * pw + x] < threshold for y in range(ph)]
        ink = sum(col)
        col_ratios.append(ink / max(1, ph))
        if _max_true_run(col) >= max(6, int(ph * 0.45)):
            col_long_line += 1

    active_rows = [r > max(0.008, min(0.10, foreground * 0.55)) for r in row_ratios]
    row_band_count = _run_count(active_rows, max_run=max(2, int(ph * 0.25)))
    active_cols = [r > max(0.008, min(0.12, foreground * 0.65)) for r in col_ratios]
    column_band_count = _run_count(active_cols, max_run=max(2, int(pw * 0.35)))

    transition_density = transition_sum / max(1, transition_den)
    horizontal_line_ratio = row_long_line / max(1, ph)
    vertical_line_ratio = col_long_line / max(1, pw)
    structure_line_ratio = horizontal_line_ratio + vertical_line_ratio

    low_information = foreground < 0.0015 or (gray_std < 3.0 and entropy < 1.0)

    # 粗粒度特征分仅用于后续回退分流。
    band_score = clamp01(row_band_count / 8.0)
    col_band_score = clamp01(column_band_count / 10.0)
    transition_score = clamp01(transition_density / 0.18)
    edge_score = clamp01(edge_density / 0.22)
    if 0.006 <= foreground <= 0.55:
        foreground_score = 1.0
    elif foreground < 0.006:
        foreground_score = clamp01(foreground / 0.006)
    else:
        foreground_score = clamp01((0.90 - foreground) / 0.35)

    text_score = (
        0.34 * band_score
        + 0.18 * col_band_score
        + 0.24 * transition_score
        + 0.14 * edge_score
        + 0.10 * foreground_score
    )
    line_score = clamp01(structure_line_ratio / 0.035)
    structure_score = 0.62 * line_score + 0.20 * edge_score + 0.18 * band_score
    entropy_score = clamp01((entropy - 4.0) / 3.0)
    std_score = clamp01((gray_std - 18.0) / 52.0)
    photo_line_penalty = 0.22 * line_score
    photo_score = clamp01(
        0.45 * entropy_score
        + 0.30 * std_score
        + 0.20 * edge_score
        - photo_line_penalty
        - 0.08 * band_score
    )

    may_be_photo = (
        entropy >= AUXILIARY_PHOTO_MIN_ENTROPY
        and text_score < AUXILIARY_PHOTO_MAX_TEXT_SCORE
        and photo_score + photo_line_penalty >= AUXILIARY_PHOTO_MIN_SCORE
    )
    grid = None
    if may_be_photo and dark >= 0.65:
        grid = _grayscale_grid(work, gray, proj, row_ratios, col_ratios)
    return {
        **({"grayscale_grid": grid} if grid is not None else {}),
        "gray_mean": round(mean, 4),
        "gray_std": round(gray_std, 4),
        "entropy": round(entropy, 4),
        "foreground_ratio": round(foreground, 6),
        "dark_pixel_ratio": round(dark, 6),
        "white_background_ratio": round(white, 6),
        "edge_density": round(edge_density, 6),
        "row_band_count": int(row_band_count),
        "column_band_count": int(column_band_count),
        "transition_density": round(transition_density, 6),
        "horizontal_line_ratio": round(horizontal_line_ratio, 6),
        "vertical_line_ratio": round(vertical_line_ratio, 6),
        "structure_line_ratio": round(structure_line_ratio, 6),
        "text_score": round(text_score, 6),
        "structure_score": round(structure_score, 6),
        "photo_score": round(photo_score, 6),
        "photo_line_penalty": round(photo_line_penalty, 6),
        "continuous_color_ratio": round(_continuous_color_ratio(work), 6) if may_be_photo else None,
        "low_information": bool(low_information),
        "analysis_width": pw,
        "analysis_height": ph,
    }


def clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def _classify_raster_probe(
    metrics: dict[str, Any],
    geometry_classification: str,
    fragment_cluster_member: bool,
) -> tuple[str, str, str, str, dict[str, Any]]:
    """依据视觉特征决定保留或通用区域回退，并记录供规划器参考的提示。"""
    text_score = safe_float(metrics.get("text_score"))
    structure_score = safe_float(metrics.get("structure_score"))
    photo_score = safe_float(metrics.get("photo_score"))
    entropy = safe_float(metrics.get("entropy"))
    row_bands = safe_int(metrics.get("row_band_count"))
    line_ratio = safe_float(metrics.get("structure_line_ratio"))

    text_like = text_score >= TEXT_SCORE_THRESHOLD and row_bands >= MIN_TEXT_ROW_BANDS
    structure_like = structure_score >= STRUCTURE_SCORE_THRESHOLD and line_ratio >= MIN_STRUCTURE_LINE_RATIO
    # Long runs of dark pixels also occur in shaded photographs. Let the existing
    # OCR chain check compact color images before allowing an image-only result.
    small_color_image = (
        geometry_classification == REGION_SMALL
        and not fragment_cluster_member
        and entropy >= AUXILIARY_PHOTO_MIN_ENTROPY
        and safe_float(metrics.get("continuous_color_ratio")) >= 0.20
        and photo_score + safe_float(metrics.get("photo_line_penalty")) >= AUXILIARY_PHOTO_MIN_SCORE
    )
    grid = metrics.get("grayscale_grid")
    # 拼图仍须走完区域识别链。只有各格均为照片候选、各路均无文字且
    # 最后一路明确返回图片块时，执行器才可采用原图。
    grid_photo = (
        grid is not None and grid.get("all_panels_shaded") is True
        and not fragment_cluster_member
        and geometry_classification in {REGION_SMALL, REGION_MEDIUM, REGION_LARGE}
    )
    source_photo_candidate = grid_photo or (
        small_color_image and text_score < AUXILIARY_PHOTO_MAX_TEXT_SCORE
        and row_bands == 0 and metrics.get("column_band_count") == 0
    )
    photo_like = photo_score >= AUXILIARY_PHOTO_MIN_SCORE and entropy >= AUXILIARY_PHOTO_MIN_ENTROPY
    clear_auxiliary_photo = (
        photo_like and text_score < AUXILIARY_PHOTO_MAX_TEXT_SCORE and not small_color_image and grid is None
    )

    hints = {
        "text_like": bool(text_like),
        "source_photo_candidate": source_photo_candidate,
        "structure_like": bool(structure_like),
        "photo_like": bool(photo_like),
        "conflicting_signals": bool(sum([text_like, structure_like, photo_like]) >= 2),
        "note": "probe hints only; Stage8 v0.3.2 does not map these hints to OCR/layout engine choice",
    }

    if metrics.get("low_information"):
        return (
            RASTER_LOW_INFORMATION,
            REGION_ACTION_PRESERVE,
            "high",
            "局部 raster 信息量极低；当前没有证据要求进入 Stage9 region fallback。",
            hints,
        )

    # 先识别连续色调图像，照片中的设备边框和裁切线也可能形成较长边缘。
    if clear_auxiliary_photo:
        return (
            RASTER_AUXILIARY_IMAGE,
            REGION_ACTION_PRESERVE,
            "medium",
            "局部 raster 呈明显连续色调/照片型特征，且缺少强文字型证据；Stage8 保留该图，不提前指定解析引擎。",
            hints,
        )

    if text_like or structure_like:
        classification = RASTER_AMBIGUOUS_CONTENT if hints["conflicting_signals"] else RASTER_CONTENT_BEARING
        return (
            classification,
            FINAL_REGION_ACTION_FALLBACK,
            "medium",
            "局部 raster 明显承载内容或存在多种视觉信号；Stage8 只判定需要 region fallback，OCR/layout/vision 选择交给 Stage9。",
            hints,
        )

    # 仅在证据足以支持低信息或辅助图像时保留，其余不确定区域安排通用回退。
    return (
        RASTER_AMBIGUOUS_CONTENT,
        FINAL_REGION_ACTION_FALLBACK,
        "low",
        "轻量视觉证据不足以证明该区域可安全忽略；Stage8 保守标记为通用 region fallback candidate。",
        hints,
    )


def raster_probe_region(
    ImageFilter: Any,
    pdf_page: Any,
    manifest_page: dict[str, Any],
    region_source: dict[str, Any],
    region_assessment: dict[str, Any],
    base_dpi: int,
    debug_crop_dir: Path | None,
    raster_cache: PageRasterCache | None = None,
) -> dict[str, Any]:
    # 已确定整页 OCR 的页面直接沿用该结论。
    if region_assessment.get("geometry_action") == REGION_ACTION_PAGE_OCR:
        return {
            "probe_completed": False,
            "probe_skipped": True,
            "skip_reason": "hard_page_fallback_already_decided",
            "classification": RASTER_SKIPPED_PAGE_OCR,
            "final_action": REGION_ACTION_PAGE_OCR,
            "probe_confidence": "high",
            "metrics": {},
            "reason": "页面已有硬 OCR 证据；Stage8 不重复看图。",
        }

    try:
        rgb, render_meta = _render_region_rgb(pdf_page, manifest_page, region_source, base_dpi, raster_cache)
        metrics = _raster_metrics(ImageFilter, rgb)
        classification, final_action, confidence, reason, probe_hints = _classify_raster_probe(
            metrics,
            str(region_assessment.get("classification")),
            bool(region_assessment.get("fragment_cluster_member")),
        )
        crop_path = None
        if debug_crop_dir is not None:
            debug_crop_dir.mkdir(parents=True, exist_ok=True)
            safe_rid = str(region_assessment.get("region_id") or "region").replace("/", "_")
            crop_file = debug_crop_dir / f"p{safe_int(manifest_page.get('page_number')):04d}_{safe_rid}.png"
            rgb.save(crop_file, format="PNG")
            crop_path = str(crop_file)

        return {
            "probe_completed": True,
            "probe_skipped": False,
            "classification": classification,
            "final_action": final_action,
            "probe_confidence": confidence,
            "render": render_meta,
            "metrics": metrics,
            "probe_hints": probe_hints,
            "reason": reason,
            "debug_crop": crop_path,
        }
    except Exception as exc:
        return {
            "probe_completed": False,
            "probe_skipped": False,
            "classification": RASTER_AMBIGUOUS_CONTENT,
            "final_action": FINAL_REGION_ACTION_FALLBACK,
            "probe_confidence": "low",
            "render": {},
            "metrics": {},
            "reason": "Lightweight probe 执行失败；不把失败误判为安全，保守进入通用 region fallback。",
            "error": f"{type(exc).__name__}: {exc}",
            "debug_crop": None,
        }


def raster_probe_inline_cluster(
    ImageFilter: Any,
    pdf_page: Any,
    manifest_page: dict[str, Any],
    cluster: dict[str, Any],
    base_dpi: int,
    debug_crop_dir: Path | None,
    raster_cache: PageRasterCache | None = None,
) -> dict[str, Any]:
    try:
        pseudo_region = {"bbox": cluster.get("context_bbox") or {}, "region_id": cluster.get("cluster_id")}
        rgb, render_meta = _render_region_rgb(pdf_page, manifest_page, pseudo_region, base_dpi, raster_cache)
        metrics = _raster_metrics(ImageFilter, rgb)
        _classification, _action, confidence, _reason, probe_hints = _classify_raster_probe(
            metrics, REGION_TINY_FRAGMENT, True
        )
        crop_path = None
        if debug_crop_dir is not None:
            debug_crop_dir.mkdir(parents=True, exist_ok=True)
            crop_file = debug_crop_dir / f"p{safe_int(manifest_page.get('page_number')):04d}_{cluster.get('cluster_id')}.png"
            rgb.save(crop_file, format="PNG")
            crop_path = str(crop_file)
        return {
            "probe_completed": True,
            "probe_skipped": False,
            "classification": "INLINE_RASTER_CONTEXT",
            "final_action": FINAL_REGION_ACTION_FALLBACK,
            "probe_confidence": confidence,
            "render": render_meta,
            "metrics": metrics,
            "probe_hints": probe_hints,
            "reason": "该 probe 只用于记录整段公式/行内 raster 上下文特征；Stage8 不再逐 glyph 选择 OCR/layout。",
            "debug_crop": crop_path,
        }
    except Exception as exc:
        return {
            "probe_completed": False,
            "probe_skipped": False,
            "classification": "INLINE_RASTER_CONTEXT",
            "final_action": FINAL_REGION_ACTION_FALLBACK,
            "probe_confidence": "low",
            "render": {},
            "metrics": {},
            "probe_hints": {},
            "reason": "Inline raster context probe 失败；context 仍保守进入 Stage9 region fallback。",
            "error": f"{type(exc).__name__}: {exc}",
            "debug_crop": None,
        }
