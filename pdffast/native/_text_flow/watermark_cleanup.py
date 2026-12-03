"""依据已确认的水印字符证据清理受污染的原始词。"""

from __future__ import annotations

from difflib import SequenceMatcher
from typing import Any

from .noise import char_rotation_strength
from .paragraph_lines import (
    PARAGRAPH_LINE_Y_HEIGHT_RATIO,
    PARAGRAPH_LINE_Y_TOLERANCE,
    get_word_bbox,
    layout_match_text,
    paragraph_bbox_union,
)
from .shared import (
    bbox_intersection_area,
    clean_text,
    finite_number,
    median_number,
    point_inside_bbox,
    raw_char_bbox,
)


def char_matches_confirmed_watermark(
    char: dict[str, Any],
    region: dict[str, Any],
) -> bool:
    """
    字符级确认 watermark occurrence。

    不使用任何固定字符表；只匹配已确认水印记录自带的证据：
    exact text + fontname + font size + rotation + bbox。
    """
    char_text = clean_text(char.get("text"))
    noise_text = clean_text(region.get("text"))

    if not char_text or not noise_text or char_text != noise_text:
        return False

    region_font = clean_text(region.get("fontname"))
    char_font = clean_text(char.get("fontname"))

    if region_font and char_font and region_font != char_font:
        return False

    region_size = region.get("font_size")
    char_size = char.get("size")

    if finite_number(region_size) and finite_number(char_size):
        if abs(float(region_size) - float(char_size)) > 1.0:
            return False

    char_rotation = char_rotation_strength(char)
    region_rotation = region.get("rotation_strength")

    if char_rotation < 0.20:
        return False

    if finite_number(region_rotation):
        if abs(char_rotation - float(region_rotation)) > 0.20:
            return False

    char_bbox_value = raw_char_bbox(char)
    region_bbox = region.get("bbox")

    if char_bbox_value is None or not isinstance(region_bbox, dict):
        return False

    max_delta = max(
        abs(char_bbox_value["x0"] - float(region_bbox["x0"])),
        abs(char_bbox_value["top"] - float(region_bbox["top"])),
        abs(char_bbox_value["x1"] - float(region_bbox["x1"])),
        abs(char_bbox_value["bottom"] - float(region_bbox["bottom"])),
    )

    return max_delta <= 1.5


def remove_one_substring(
    value: str,
    token: str,
) -> tuple[str, bool]:
    if not value or not token:
        return value, False

    index = value.find(token)
    if index < 0:
        return value, False

    return (
        value[:index]
        + value[index + len(token):],
        True,
    )


def select_cleaned_word_char_band(
    word_bbox: dict[str, float],
    cleaned_text: str,
    kept_chars: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """
    在“被旋转水印拉高或拉宽的原始词边界框”内部，找回真正属于该 word 的
    单一物理文本行 bbox。

    背景：pdfplumber 可能把一个旋转大字水印字符粘进普通正文 word，导致 raw word
    的 bbox 跨越后续多行。若仅把 watermark 字符从 text 删除、再对巨型 bbox 内所有
    非水印 chars 做 union，会把邻近正文行也吸进 cleaned word，影响段落重建
    行聚合和 reading order。

    这里不使用页码/固定字符串，只使用：
    1) 已确认去除 watermark 后的 cleaned_text；
    2) char 真实几何；
    3) raw word 原始 top 作为“该 word 起始物理行”的弱锚点。

    做法：
    - 将非水印 chars 按垂直基线聚成若干 visual bands；
    - 对每个 band 按 x 排序后与 cleaned_text 做字符序列相似度；
    - 优先选择文本匹配高、且 top 最接近 raw word.top 的 band；
    - 返回该 band 的 bbox + 真实字符序列。bbox 只取该物理行，绝不把后续物理行一起 union；
    - v0.3.16 同时保留 band_text，用于解决“正文字符与水印字符同字形”时误删了错误 occurrence 的问题。
    """
    if not kept_chars or not cleaned_text:
        return None

    # 使用段落重建的视觉行容差，避免把相邻行的字符并入词内。
    y_tolerance = max(
        PARAGRAPH_LINE_Y_TOLERANCE,
        2.5,
    )

    ordered = sorted(
        kept_chars,
        key=lambda item: (
            float(item["bbox"]["top"]),
            float(item["bbox"]["x0"]),
        ),
    )

    bands: list[list[dict[str, Any]]] = []

    for item in ordered:
        bbox = item["bbox"]
        center_y = (
            float(bbox["top"])
            + float(bbox["bottom"])
        ) / 2.0

        best_index: int | None = None
        best_delta: float | None = None

        for index, band in enumerate(bands):
            centers = [
                (
                    float(member["bbox"]["top"])
                    + float(member["bbox"]["bottom"])
                ) / 2.0
                for member in band
            ]
            band_center = median_number(centers)
            if band_center is None:
                continue

            heights = [
                max(
                    1.0,
                    float(member["bbox"]["bottom"])
                    - float(member["bbox"]["top"]),
                )
                for member in band
            ]
            band_height = median_number(heights) or 1.0
            current_height = max(
                1.0,
                float(bbox["bottom"])
                - float(bbox["top"]),
            )
            tolerance = max(
                y_tolerance,
                min(band_height, current_height)
                * PARAGRAPH_LINE_Y_HEIGHT_RATIO,
            )
            delta = abs(center_y - band_center)
            if delta <= tolerance and (best_delta is None or delta < best_delta):
                best_index = index
                best_delta = delta

        if best_index is None:
            bands.append([item])
        else:
            bands[best_index].append(item)

    target_norm = layout_match_text(cleaned_text)
    if not target_norm:
        return None

    best_band: list[dict[str, Any]] | None = None
    best_score: tuple[float, float, int] | None = None

    for band in bands:
        spatial = sorted(
            band,
            key=lambda item: (
                float(item["bbox"]["x0"]),
                float(item["bbox"]["top"]),
            ),
        )
        band_text = "".join(
            str(item.get("text") or "")
            for item in spatial
        )
        band_norm = layout_match_text(band_text)
        if not band_norm:
            continue

        matcher = SequenceMatcher(
            None,
            target_norm,
            band_norm,
            autojunk=False,
        )
        ratio = matcher.ratio()

        band_bbox = paragraph_bbox_union(
            [item["bbox"] for item in band]
        )
        if band_bbox is None:
            continue

        top_delta = abs(
            float(band_bbox["top"])
            - float(word_bbox["top"])
        )

        # ratio 为主；同分时选更接近 raw word 起始 top 的物理行；
        # 再同分时选字符更多的一行。
        score = (
            ratio,
            -top_delta,
            len(band_norm),
        )

        if best_score is None or score > best_score:
            best_score = score
            best_band = band

    if best_band is None or best_score is None:
        return None

    # 必须有较强文本支持；否则宁可不改 bbox，也不凭几何猜。
    if best_score[0] < 0.60:
        return None

    selected_bbox = paragraph_bbox_union(
        [item["bbox"] for item in best_band]
    )
    if selected_bbox is None:
        return None

    selected_spatial = sorted(
        best_band,
        key=lambda item: (
            float(item["bbox"]["x0"]),
            float(item["bbox"]["top"]),
        ),
    )
    selected_text = clean_text(
        "".join(
            str(item.get("text") or "")
            for item in selected_spatial
        )
    ).strip()

    return {
        "bbox": selected_bbox,
        "text": selected_text,
        "match_ratio": float(best_score[0]),
    }


def strip_confirmed_watermark_from_word(
    word: dict[str, Any],
    raw_page: dict[str, Any],
    regions: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, int, bool]:
    """
    从快照词中移除与已确认水印证据精确匹配的字符。

    按字符证据局部清理，保留页面快照原始内容。

    v0.3.15 额外修复：
    若旋转水印把 raw word bbox 拉成跨多行巨型 bbox，删除 watermark 字符后不能
    对 bbox 内“所有剩余 chars”做 union；否则邻近正文行会被误吸进 cleaned word。
    改为按 char baseline + cleaned_text 匹配选回真正单一物理行。
    """
    if not regions:
        return dict(word), 0, False

    word_bbox = get_word_bbox(word)

    if word_bbox is None:
        return dict(word), 0, False

    intersecting_regions = [
        region
        for region in regions
        if isinstance(region.get("bbox"), dict)
        and bbox_intersection_area(
            word_bbox,
            region["bbox"],
        ) > 0
    ]

    if not intersecting_regions:
        return dict(word), 0, False

    matched_regions: list[dict[str, Any]] = []
    kept_chars: list[dict[str, Any]] = []

    for char in raw_page.get("chars", []):
        if not isinstance(char, dict):
            continue

        char_bbox_value = raw_char_bbox(char)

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
            word_bbox,
            tolerance=1.0,
        ):
            continue

        matched_region = next(
            (
                region
                for region
                in intersecting_regions
                if char_matches_confirmed_watermark(
                    char,
                    region,
                )
            ),
            None,
        )

        if matched_region is not None:
            matched_regions.append(
                matched_region
            )
            continue

        kept_chars.append(
            {
                "text": char.get("text"),
                "bbox": char_bbox_value,
            }
        )

    if not matched_regions:
        return dict(word), 0, False

    cleaned_text = clean_text(
        word.get("text")
    )
    removed = 0

    # 同一个 watermark occurrence 可能因 bbox 搜索被重复遇到，
    # 这里按 occurrence 几何去重后再从 raw word text 中各删除一次。
    unique_regions: list[dict[str, Any]] = []
    seen_region_keys: set[tuple[Any, ...]] = set()
    for region in matched_regions:
        bbox = region.get("bbox") or {}
        key = (
            clean_text(region.get("text")),
            round(float(bbox.get("x0", 0.0)), 3),
            round(float(bbox.get("top", 0.0)), 3),
            round(float(bbox.get("x1", 0.0)), 3),
            round(float(bbox.get("bottom", 0.0)), 3),
        )
        if key in seen_region_keys:
            continue
        seen_region_keys.add(key)
        unique_regions.append(region)

    for region in unique_regions:
        token = clean_text(
            region.get("text")
        )

        cleaned_text, changed = (
            remove_one_substring(
                cleaned_text,
                token,
            )
        )

        if changed:
            removed += 1

    cleaned_text = cleaned_text.strip()

    # bbox 内存在 confirmed watermark char，并不等于当前快照词的文本
    # 一定包含该 watermark token。若没有真正从 word text 删除任何字符，
    # 说明这个 word 只是几何上被水印 bbox 穿过；此时必须保持原 word/bbox 不变。
    if removed <= 0:
        return dict(word), 0, False

    if not cleaned_text:
        return None, removed, True

    copied = dict(word)
    copied["text"] = cleaned_text

    kept_band = select_cleaned_word_char_band(
        word_bbox=word_bbox,
        cleaned_text=cleaned_text,
        kept_chars=kept_chars,
    )

    if kept_band is not None:
        kept_bbox = kept_band.get("bbox")
        if isinstance(kept_bbox, dict):
            copied["x0"] = kept_bbox["x0"]
            copied["top"] = kept_bbox["top"]
            copied["x1"] = kept_bbox["x1"]
            copied["bottom"] = kept_bbox["bottom"]

        # 关键：若 char-band 与当前 cleaned_text 高匹配，优先信任
        # “排除已确认 watermark char 后的真实物理行字符序列”。
        # 这避免正文中存在同字形字符时，stage63_remove_one_substring
        # 误删第一个合法 occurrence，却把真正 watermark occurrence 留在后面。
        band_text = clean_text(kept_band.get("text")).strip()
        band_ratio = kept_band.get("match_ratio")
        if (
            band_text
            and finite_number(band_ratio)
            and float(band_ratio) >= 0.82
        ):
            copied["text"] = band_text

    return copied, removed, True
