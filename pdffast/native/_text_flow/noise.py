"""
识别页码、重复页眉页脚和斜向水印，并记录建议动作。

候选保留页号、文本、位置等原始证据，供下游据此决定是否排除。
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from .inputs import (
    structure_page_index,
    validate_inputs,
)
from .shared import (
    NOISE_VERSION,
    PIPELINE_VERSION,
    bbox_ratios,
    bbox_union,
    clean_text,
    finite_number,
    group_words_into_lines,
    normalize_bbox,
)


# 页眉 / 页脚只在页面边缘区域判断。
HEADER_ZONE_RATIO = 0.12
FOOTER_ZONE_RATIO = 0.88

# 重复页眉 / 页脚至少跨 3 页。
REPEAT_MIN_PAGES = 3

# repeated header/footer 只有“原始文本完全一致”
# 且页面连续/近连续时，才允许建议 KEEP_FIRST。
KEEP_FIRST_MIN_PAGES = 5
KEEP_FIRST_MAX_PAGE_GAP = 2

# 位置聚类桶。只用于把“同一位置附近”的重复文本聚在一起。
POSITION_BUCKET = 0.04

# 大字斜向水印。
WATERMARK_MIN_FONT_SIZE = 24.0
WATERMARK_MIN_PAGES = 3
WATERMARK_BODY_MIN_RATIO = 0.12
WATERMARK_BODY_MAX_RATIO = 0.88


PAGE_RATIO_RE = re.compile(
    r"^\s*(\d{1,4})\s*/\s*(\d{1,4})\s*$"
)

BARE_PAGE_NUMBER_RE = re.compile(
    r"^\s*(\d{1,4})\s*$"
)

INNER_PAGE_NUMBER_RE = re.compile(
    r"^\s*[-–—]\s*(\d{1,4})\s*[-–—]\s*$"
)


def position_bucket(
    ratio: float,
) -> int:
    return int(
        round(
            ratio
            / POSITION_BUCKET
        )
    )


# =============================================================================
# 页面边缘的文本行
# =============================================================================


def valid_words(
    raw_page: dict[str, Any],
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []

    for word in raw_page.get(
        "words",
        [],
    ):
        if not isinstance(word, dict):
            continue

        text = clean_text(
            word.get("text")
        )

        bbox = normalize_bbox(word)

        if not text or bbox is None:
            continue

        result.append(
            {
                "text": text,
                "bbox": bbox,
            }
        )

    return result


def boundary_lines(
    raw_page: dict[str, Any],
) -> list[dict[str, Any]]:
    width = float(
        raw_page.get(
            "width",
            0.0,
        )
        or 0.0
    )
    height = float(
        raw_page.get(
            "height",
            0.0,
        )
        or 0.0
    )

    if width <= 0 or height <= 0:
        return []

    result: list[
        dict[str, Any]
    ] = []

    for words in group_words_into_lines(
        valid_words(raw_page)
    ):
        bbox = bbox_union(
            [
                item["bbox"]
                for item in words
            ]
        )

        if bbox is None:
            continue

        ratio = bbox_ratios(
            bbox,
            width,
            height,
        )

        zone: str | None = None

        if (
            ratio["y_ratio"]
            <= HEADER_ZONE_RATIO
        ):
            zone = "header"

        elif (
            ratio["y_ratio"]
            >= FOOTER_ZONE_RATIO
        ):
            zone = "footer"

        if zone is None:
            continue

        ordered = sorted(
            words,
            key=lambda item:
                item["bbox"]["x0"],
        )

        text = clean_text(
            " ".join(
                item["text"]
                for item in ordered
            )
        )

        if not text:
            continue

        result.append(
            {
                "text": text,
                "bbox": bbox,
                "zone": zone,
                **ratio,
            }
        )

    return result


# =============================================================================
# 页码候选
# =============================================================================


def is_plausible_ratio_page_number(
    text: str,
) -> tuple[int, int] | None:
    match = PAGE_RATIO_RE.fullmatch(
        text
    )

    if match is None:
        return None

    numerator = int(
        match.group(1)
    )
    denominator = int(
        match.group(2)
    )

    if (
        numerator < 0
        or denominator <= 0
        or numerator > denominator
    ):
        return None

    return numerator, denominator


def detect_ratio_page_numbers(
    snapshot_pages: dict[int, dict[str, Any]],
) -> list[dict[str, Any]]:
    groups: dict[
        tuple[str, int, int, int],
        list[dict[str, Any]],
    ] = defaultdict(list)

    for page_number, raw_page in snapshot_pages.items():
        for line in boundary_lines(
            raw_page
        ):
            parsed = (
                is_plausible_ratio_page_number(
                    line["text"]
                )
            )

            if parsed is None:
                continue

            numerator, denominator = parsed

            key = (
                line["zone"],
                denominator,
                position_bucket(
                    line["x_ratio"]
                ),
                position_bucket(
                    line["y_ratio"]
                ),
            )

            groups[key].append(
                {
                    "page_number":
                        page_number,
                    "printed_value":
                        numerator,
                    "text":
                        line["text"],
                    "bbox":
                        line["bbox"],
                    "x_ratio":
                        line["x_ratio"],
                    "y_ratio":
                        line["y_ratio"],
                }
            )

    candidates: list[
        dict[str, Any]
    ] = []

    for (
        zone,
        denominator,
        _,
        _,
    ), occurrences in groups.items():
        pages = sorted(
            {
                item["page_number"]
                for item in occurrences
            }
        )

        # N/M 本身已经很强，但仍要求至少跨 2 页，
        # 避免正文边缘单次出现比例值。
        if len(pages) < 2:
            continue

        candidates.append(
            {
                "type": "page_number",
                "subtype": "ratio",
                "text": f"N/{denominator}",
                "zone": zone,
                "pages": pages,
                "page_count":
                    len(pages),
                "occurrences":
                    occurrences,
                "reason":
                    "页面边缘重复出现 N/M 形式页码",
            }
        )

    return candidates


def sequential_score(
    occurrences: list[dict[str, Any]],
) -> float:
    ordered = sorted(
        occurrences,
        key=lambda item:
            item["page_number"],
    )

    if len(ordered) < 3:
        return 0.0

    good = 0
    total = 0

    for left, right in zip(
        ordered,
        ordered[1:],
    ):
        page_delta = (
            right["page_number"]
            - left["page_number"]
        )

        value_delta = (
            right["printed_value"]
            - left["printed_value"]
        )

        if page_delta <= 0:
            continue

        total += 1

        if page_delta == value_delta:
            good += 1

    return (
        good / total
        if total > 0
        else 0.0
    )


def detect_bare_page_numbers(
    snapshot_pages: dict[int, dict[str, Any]],
) -> list[dict[str, Any]]:
    groups: dict[
        tuple[str, int, int],
        list[dict[str, Any]],
    ] = defaultdict(list)

    for page_number, raw_page in snapshot_pages.items():
        for line in boundary_lines(
            raw_page
        ):
            match = BARE_PAGE_NUMBER_RE.fullmatch(
                line["text"]
            )

            if match is None:
                continue

            value = int(
                match.group(1)
            )

            key = (
                line["zone"],
                position_bucket(
                    line["x_ratio"]
                ),
                position_bucket(
                    line["y_ratio"]
                ),
            )

            groups[key].append(
                {
                    "page_number":
                        page_number,
                    "printed_value":
                        value,
                    "text":
                        line["text"],
                    "bbox":
                        line["bbox"],
                    "x_ratio":
                        line["x_ratio"],
                    "y_ratio":
                        line["y_ratio"],
                }
            )

    candidates: list[
        dict[str, Any]
    ] = []

    for (
        zone,
        _,
        _,
    ), occurrences in groups.items():
        pages = sorted(
            {
                item["page_number"]
                for item in occurrences
            }
        )

        if len(pages) < 3:
            continue

        score = sequential_score(
            occurrences
        )

        if score < 0.70:
            continue

        candidates.append(
            {
                "type": "page_number",
                "subtype": "bare_integer",
                "text": "sequential_integer",
                "zone": zone,
                "pages": pages,
                "page_count":
                    len(pages),
                "sequence_score":
                    round(score, 4),
                "occurrences":
                    occurrences,
                "reason":
                    "页面边缘整数随物理页连续递增",
            }
        )

    return candidates


def detect_inner_page_numbers(
    snapshot_pages: dict[int, dict[str, Any]],
) -> list[dict[str, Any]]:
    """
    识别附件内部装饰页码，例如：

        - 1 -
        - 2 -
        - 3 -

    必须位于页面边缘、位置稳定，并且数值随物理页连续递增。
    """
    groups: dict[
        tuple[str, int, int],
        list[dict[str, Any]],
    ] = defaultdict(list)

    for page_number, raw_page in snapshot_pages.items():
        for line in boundary_lines(raw_page):
            match = INNER_PAGE_NUMBER_RE.fullmatch(
                line["text"]
            )

            if match is None:
                continue

            value = int(match.group(1))

            key = (
                line["zone"],
                position_bucket(line["x_ratio"]),
                position_bucket(line["y_ratio"]),
            )

            groups[key].append(
                {
                    "page_number": page_number,
                    "printed_value": value,
                    "text": line["text"],
                    "bbox": line["bbox"],
                    "x_ratio": line["x_ratio"],
                    "y_ratio": line["y_ratio"],
                }
            )

    candidates: list[dict[str, Any]] = []

    for (zone, _, _), occurrences in groups.items():
        pages = sorted(
            {
                item["page_number"]
                for item in occurrences
            }
        )

        if len(pages) < 3:
            continue

        score = sequential_score(
            occurrences
        )

        if score < 0.70:
            continue

        candidates.append(
            {
                "type": "page_number",
                "subtype":
                    "inner_sequential_decorated_integer",
                "text": "- N -",
                "zone": zone,
                "pages": pages,
                "page_count": len(pages),
                "sequence_score":
                    round(score, 4),
                "occurrences":
                    occurrences,
                "reason":
                    "页面边缘装饰整数随物理页连续递增",
            }
        )

    return candidates


# =============================================================================
# 重复页眉和页脚
# =============================================================================


def normalized_repeat_text(
    text: str,
) -> str:
    value = clean_text(text)

    # 对重复页眉页脚，数字通常属于日期/编号变化。
    # 只做轻量归一化，不去掉文字。
    value = re.sub(
        r"\d+",
        "#",
        value,
    )

    return value


def max_page_gap(
    pages: list[int],
) -> int | None:
    ordered = sorted(set(pages))

    if len(ordered) < 2:
        return None

    return max(
        right - left
        for left, right in zip(
            ordered,
            ordered[1:],
        )
    )


def detect_repeated_boundary_text(
    snapshot_pages: dict[int, dict[str, Any]],
) -> list[dict[str, Any]]:
    """
    repeated header/footer 分两层：

    exact:
      原始文本完全相同。
      这是强重复证据，未来才可能 KEEP_FIRST。

    pattern:
      仅“数字替换为 # 后”格式相同，但原始文本不同。
      只能说明版式相似，不能证明是同一附件/同一标题。
      因此只能 REVIEW。

    "- N -" 形式的连续附件页码在这里排除，
    由 detect_inner_page_numbers 单独处理。
    """
    exact_groups: dict[
        tuple[str, str, int, int],
        list[dict[str, Any]],
    ] = defaultdict(list)

    pattern_groups: dict[
        tuple[str, str, int, int],
        list[dict[str, Any]],
    ] = defaultdict(list)

    for page_number, raw_page in snapshot_pages.items():
        for line in boundary_lines(raw_page):
            raw_text = clean_text(
                line["text"]
            )

            if not raw_text:
                continue

            if (
                is_plausible_ratio_page_number(
                    raw_text
                )
                is not None
            ):
                continue

            if BARE_PAGE_NUMBER_RE.fullmatch(
                raw_text
            ):
                continue

            if INNER_PAGE_NUMBER_RE.fullmatch(
                raw_text
            ):
                continue

            if len(raw_text) < 2:
                continue

            x_bucket = position_bucket(
                line["x_ratio"]
            )
            y_bucket = position_bucket(
                line["y_ratio"]
            )

            occurrence = {
                "page_number":
                    page_number,
                "text":
                    raw_text,
                "bbox":
                    line["bbox"],
                "x_ratio":
                    line["x_ratio"],
                "y_ratio":
                    line["y_ratio"],
            }

            exact_groups[
                (
                    line["zone"],
                    raw_text,
                    x_bucket,
                    y_bucket,
                )
            ].append(
                occurrence
            )

            normalized = normalized_repeat_text(
                raw_text
            )

            pattern_groups[
                (
                    line["zone"],
                    normalized,
                    x_bucket,
                    y_bucket,
                )
            ].append(
                occurrence
            )

    candidates: list[dict[str, Any]] = []

    # 强候选：原始文本完全一致。
    for (
        zone,
        raw_text,
        _,
        _,
    ), occurrences in exact_groups.items():
        pages = sorted(
            {
                item["page_number"]
                for item in occurrences
            }
        )

        if len(pages) < REPEAT_MIN_PAGES:
            continue

        candidate_type = (
            "repeated_header"
            if zone == "header"
            else "repeated_footer"
        )

        candidates.append(
            {
                "type": candidate_type,
                "subtype":
                    "exact_repeated_boundary_text",
                "grouping_mode": "exact",
                "text": raw_text,
                "zone": zone,
                "pages": pages,
                "page_count": len(pages),
                "max_page_gap":
                    max_page_gap(pages),
                "occurrences":
                    occurrences,
                "reason":
                    "原始边界文本完全相同且跨多页重复出现",
            }
        )

    # 弱候选：归一化后格式相同，但原始文本有差异。
    for (
        zone,
        normalized,
        _,
        _,
    ), occurrences in pattern_groups.items():
        pages = sorted(
            {
                item["page_number"]
                for item in occurrences
            }
        )

        if len(pages) < REPEAT_MIN_PAGES:
            continue

        distinct_texts = sorted(
            {
                clean_text(
                    item["text"]
                )
                for item in occurrences
                if clean_text(
                    item["text"]
                )
            }
        )

        # 原文只有一种时，exact candidate 已覆盖。
        if len(distinct_texts) <= 1:
            continue

        candidate_type = (
            "repeated_header"
            if zone == "header"
            else "repeated_footer"
        )

        candidates.append(
            {
                "type": candidate_type,
                "subtype":
                    "pattern_repeated_boundary_text",
                "grouping_mode":
                    "pattern",
                "text":
                    normalized,
                "zone":
                    zone,
                "pages":
                    pages,
                "page_count":
                    len(pages),
                "max_page_gap":
                    max_page_gap(pages),
                "distinct_text_count":
                    len(distinct_texts),
                "distinct_texts":
                    distinct_texts,
                "occurrences":
                    occurrences,
                "reason":
                    "数字归一化后格式相似，但原始文本存在差异",
            }
        )

    return candidates


# =============================================================================
# 水印候选
# =============================================================================


def char_rotation_strength(
    char: dict[str, Any],
) -> float:
    matrix = char.get(
        "matrix"
    )

    if (
        not isinstance(matrix, (list, tuple))
        or len(matrix) < 4
    ):
        return 0.0

    try:
        b = abs(
            float(matrix[1])
        )
        c = abs(
            float(matrix[2])
        )
    except (
        TypeError,
        ValueError,
    ):
        return 0.0

    return max(b, c)


def detect_watermarks(
    snapshot_pages: dict[int, dict[str, Any]],
) -> list[dict[str, Any]]:
    groups: dict[
        tuple[str, str, int],
        list[dict[str, Any]],
    ] = defaultdict(list)

    for page_number, raw_page in snapshot_pages.items():
        width = float(
            raw_page.get(
                "width",
                0.0,
            )
            or 0.0
        )
        height = float(
            raw_page.get(
                "height",
                0.0,
            )
            or 0.0
        )

        if width <= 0 or height <= 0:
            continue

        for char in raw_page.get(
            "chars",
            [],
        ):
            if not isinstance(char, dict):
                continue

            text = clean_text(
                char.get("text")
            )

            if not text:
                continue

            # 当前只针对非常短的大字水印。
            if len(text) > 4:
                continue

            size = char.get("size")

            if not finite_number(size):
                continue

            if (
                float(size)
                < WATERMARK_MIN_FONT_SIZE
            ):
                continue

            rotation = (
                char_rotation_strength(
                    char
                )
            )

            # 斜向 / 旋转文字是强水印信号。
            if rotation < 0.20:
                continue

            bbox = normalize_bbox(char)

            if bbox is None:
                continue

            ratios = bbox_ratios(
                bbox,
                width,
                height,
            )

            if not (
                WATERMARK_BODY_MIN_RATIO
                <= ratios["x_ratio"]
                <= WATERMARK_BODY_MAX_RATIO
                and
                WATERMARK_BODY_MIN_RATIO
                <= ratios["y_ratio"]
                <= WATERMARK_BODY_MAX_RATIO
            ):
                continue

            fontname = clean_text(
                char.get("fontname")
            )

            size_bucket = int(
                round(
                    float(size)
                    / 4.0
                )
            )

            key = (
                text,
                fontname,
                size_bucket,
            )

            groups[key].append(
                {
                    "page_number":
                        page_number,
                    "text":
                        text,
                    "bbox":
                        bbox,
                    "x_ratio":
                        ratios[
                            "x_ratio"
                        ],
                    "y_ratio":
                        ratios[
                            "y_ratio"
                        ],
                    "fontname":
                        fontname,
                    "font_size":
                        float(size),
                    "rotation_strength":
                        rotation,
                }
            )

    candidates: list[
        dict[str, Any]
    ] = []

    for (
        text,
        fontname,
        _,
    ), occurrences in groups.items():
        pages = sorted(
            {
                item["page_number"]
                for item in occurrences
            }
        )

        if len(pages) < WATERMARK_MIN_PAGES:
            continue

        candidates.append(
            {
                "type": "watermark",
                "subtype":
                    "repeated_large_rotated_text",
                "text": text,
                "fontname":
                    fontname,
                "pages":
                    pages,
                "page_count":
                    len(pages),
                "occurrences":
                    occurrences,
                "reason":
                    "大字号旋转文字跨多页重复出现",
            }
        )

    return candidates


# =============================================================================
# 候选动作的保守判定
# =============================================================================


def assign_candidate_action(
    candidate: dict[str, Any],
) -> None:
    """
    当前只给建议动作，不真正删除。

    AUTO_REMOVE:
      - ratio / bare / inner sequential page number；
      - 多页重复大字旋转水印。

    KEEP_FIRST:
      - 必须是 repeated header/footer 的 exact 分组；
      - 原始文本完全一致；
      - 至少重复 KEEP_FIRST_MIN_PAGES 页；
      - occurrence 最大页距不超过 KEEP_FIRST_MAX_PAGE_GAP。

    REVIEW:
      - 仅格式相似、原始文本/关键数字不同；
      - 或重复次数/页面连续性不足。
    """
    candidate_type = str(
        candidate.get("type", "")
    )

    if candidate_type in {
        "page_number",
        "watermark",
    }:
        candidate["action"] = "auto_remove"
        candidate["action_reason"] = (
            "几何与序列/重复证据足够强，可在后续规范化结果中自动移除"
        )
        return

    if candidate_type in {
        "repeated_header",
        "repeated_footer",
    }:
        grouping_mode = str(
            candidate.get(
                "grouping_mode",
                "pattern",
            )
        )

        if grouping_mode != "exact":
            candidate["action"] = "review"
            candidate["action_reason"] = (
                "仅格式相似，原始文本或关键数字存在差异；"
                "不能证明属于同一重复内容"
            )
            return

        page_count = int(
            candidate.get(
                "page_count",
                0,
            )
            or 0
        )

        gap = candidate.get(
            "max_page_gap"
        )

        gap_ok = (
            gap is None
            or (
                isinstance(gap, int)
                and gap
                <= KEEP_FIRST_MAX_PAGE_GAP
            )
        )

        if (
            page_count >= KEEP_FIRST_MIN_PAGES
            and gap_ok
        ):
            candidate["action"] = "keep_first"
            candidate["action_reason"] = (
                "原始文本完全一致，且在连续/近连续页面高频重复；"
                "后续可保留第一次并压缩重复项"
            )
        else:
            candidate["action"] = "review"
            candidate["action_reason"] = (
                "原始文本重复，但页数或页面连续性不足；暂不自动压缩"
            )
        return

    candidate["action"] = "review"
    candidate["action_reason"] = (
        "未命中安全自动处理规则"
    )


def assign_candidate_actions(
    candidates: list[dict[str, Any]],
) -> None:
    for candidate in candidates:
        assign_candidate_action(
            candidate
        )


# =============================================================================
# 候选结果汇总
# =============================================================================


def add_structure_context(
    candidates: list[dict[str, Any]],
    structure_pages: dict[int, dict[str, Any]],
) -> None:
    for candidate in candidates:
        for occurrence in candidate.get(
            "occurrences",
            [],
        ):
            page_number = int(
                occurrence["page_number"]
            )

            structure_page = (
                structure_pages.get(
                    page_number,
                    {},
                )
            )

            document_structure = (
                structure_page.get(
                    "document_structure",
                    {}
                )
                if isinstance(
                    structure_page,
                    dict,
                )
                else {}
            )

            if not isinstance(
                document_structure,
                dict,
            ):
                document_structure = {}

            occurrence["section_id"] = (
                document_structure.get(
                    "section_id"
                )
            )

            occurrence["zone_type"] = (
                document_structure.get(
                    "zone_type"
                )
            )


def sort_candidates(
    candidates: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    priority = {
        "page_number": 0,
        "repeated_header": 1,
        "repeated_footer": 2,
        "watermark": 3,
    }

    return sorted(
        candidates,
        key=lambda item: (
            priority.get(
                str(item.get("type")),
                99,
            ),
            str(item.get("text", "")),
            item.get(
                "pages",
                [999999],
            )[0],
        ),
    )


def assign_candidate_ids(
    candidates: list[dict[str, Any]],
) -> None:
    counters: dict[str, int] = (
        defaultdict(int)
    )

    prefix = {
        "page_number": "page_number",
        "repeated_header": "header",
        "repeated_footer": "footer",
        "watermark": "watermark",
    }

    for candidate in candidates:
        candidate_type = str(
            candidate["type"]
        )

        counters[
            candidate_type
        ] += 1

        candidate["candidate_id"] = (
            f"{prefix.get(candidate_type, 'noise')}_"
            f"{counters[candidate_type]:03d}"
        )


def build_noise_result(
    snapshot_meta: dict[str, Any],
    snapshot_pages: dict[int, dict[str, Any]],
    structure: dict[str, Any],
) -> dict[str, Any]:
    """识别页面噪声并汇总每组候选及建议动作。"""
    source_file = validate_inputs(
        snapshot_meta,
        snapshot_pages,
        structure,
    )

    structure_pages = (
        structure_page_index(
            structure
        )
    )

    candidates = (
        detect_ratio_page_numbers(
            snapshot_pages
        )
        + detect_bare_page_numbers(
            snapshot_pages
        )
        + detect_inner_page_numbers(
            snapshot_pages
        )
        + detect_repeated_boundary_text(
            snapshot_pages
        )
        + detect_watermarks(
            snapshot_pages
        )
    )

    candidates = sort_candidates(
        candidates
    )

    assign_candidate_ids(
        candidates
    )

    assign_candidate_actions(
        candidates
    )

    add_structure_context(
        candidates,
        structure_pages,
    )

    type_counts: dict[
        str,
        int,
    ] = defaultdict(int)

    occurrence_counts: dict[
        str,
        int,
    ] = defaultdict(int)

    action_counts: dict[
        str,
        int,
    ] = defaultdict(int)

    for candidate in candidates:
        candidate_type = str(
            candidate["type"]
        )

        type_counts[
            candidate_type
        ] += 1

        occurrence_counts[
            candidate_type
        ] += len(
            candidate.get(
                "occurrences",
                []
            )
        )

        action_counts[
            str(
                candidate.get(
                    "action",
                    "review",
                )
            )
        ] += 1

    return {
        "stage": "6.1",
        "version": NOISE_VERSION,
        "pipeline_version": PIPELINE_VERSION,
        "source_file": source_file,
        "page_count":
            len(snapshot_pages),
        "candidate_count":
            len(candidates),
        "candidate_type_counts":
            dict(type_counts),
        "occurrence_type_counts":
            dict(occurrence_counts),
        "action_counts":
            dict(action_counts),
        "noise_candidates":
            candidates,

        # 记录噪声候选和建议动作，由下游按证据排除。
        "text_modified": False,
        "quality_gate_completed":
            False,
        "stage_status": {
            "algorithm_baseline":
                NOISE_VERSION,
            "sealed":
                True,
            "scope":
                "noise_candidate_detection_only",
        },
    }
