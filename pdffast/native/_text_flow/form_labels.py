"""依据词和行的几何关系恢复跨行表单标签及其值的顺序。"""

from __future__ import annotations

from typing import Any

from .paragraph_lines import (
    join_words,
    paragraph_bbox_union,
)
from .shared import (
    clean_text,
    median_number,
)


FORM_LABEL_MAX_CHARS = 24
FORM_LABEL_MIN_X_SHIFT = 18.0
FORM_LABEL_VALUE_X_TOLERANCE = 10.0
FORM_LABEL_MAX_VERTICAL_GAP_RATIO = 1.8
FORM_LABEL_INLINE_MAX_PREFIX_WORDS = 3


def split_inline_multiline_form_labels(
    lines: list[dict[str, Any]],
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    """
    把“左侧短 label 与右侧多行 value 的某一行处在同一视觉基线”拆开。

    典型几何不是按字段名判断，而是：
    - 当前视觉行左端存在一个很短、以 : / ：结尾的 label；
    - 同一视觉行右侧还有 value；
    - 前一行、后一行都从与该 value 近似相同的 x0 开始，说明右侧是多行 value run；
    - label 明显位于 value 列左侧。

    只做结构拆分，不改任何字符。拆开后继续交给
    stage63_reorder_multiline_form_labels 把 label 移到整段 value run 前面。
    """
    if len(lines) < 3:
        return lines, []

    output: list[dict[str, Any]] = []
    diagnostics: list[dict[str, Any]] = []

    def make_subline(
        source: dict[str, Any],
        words: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        if not words:
            return None

        bboxes = [
            item.get("bbox")
            for item in words
            if isinstance(item.get("bbox"), dict)
        ]
        bbox = paragraph_bbox_union(bboxes)
        if bbox is None:
            return None

        word_texts = [
            clean_text(item.get("text"))
            for item in words
            if clean_text(item.get("text"))
        ]
        if not word_texts:
            return None

        copied = dict(source)
        copied["text"] = join_words(
            words
        )
        copied["bbox"] = bbox
        copied["word_count"] = len(words)
        copied["char_count"] = len(copied["text"])
        copied["source_word_indices"] = [
            int(item.get("source_word_index", -1))
            for item in words
        ]
        copied["median_word_height"] = round(
            median_number(
                [
                    float(item.get("height", 0.0) or 0.0)
                    for item in words
                    if float(item.get("height", 0.0) or 0.0) > 0
                ]
            )
            or float(source.get("median_word_height", 0.0) or 0.0),
            4,
        )
        copied["_stage63_words"] = [dict(item) for item in words]
        return copied

    for index, line in enumerate(lines):
        words = line.get("_stage63_words")

        if (
            index == 0
            or index >= len(lines) - 1
            or not isinstance(words, list)
            or len(words) < 2
        ):
            output.append(line)
            continue

        previous_bbox = lines[index - 1].get("bbox")
        following_bbox = lines[index + 1].get("bbox")

        if not isinstance(previous_bbox, dict) or not isinstance(following_bbox, dict):
            output.append(line)
            continue

        split_applied = False

        max_prefix = min(
            FORM_LABEL_INLINE_MAX_PREFIX_WORDS,
            len(words) - 1,
        )

        for split_at in range(1, max_prefix + 1):
            left_words = words[:split_at]
            right_words = words[split_at:]

            left_text = join_words(left_words)
            left_text = clean_text(left_text)

            if (
                not left_text
                or len(left_text) > FORM_LABEL_MAX_CHARS
                or not left_text.endswith((":", "："))
            ):
                continue

            left_bbox = paragraph_bbox_union(
                [item.get("bbox") for item in left_words if isinstance(item.get("bbox"), dict)]
            )
            right_bbox = paragraph_bbox_union(
                [item.get("bbox") for item in right_words if isinstance(item.get("bbox"), dict)]
            )

            if left_bbox is None or right_bbox is None:
                continue

            right_x = float(right_bbox["x0"])

            if right_x - float(left_bbox["x0"]) < FORM_LABEL_MIN_X_SHIFT:
                continue

            if float(left_bbox["x1"]) > right_x + FORM_LABEL_VALUE_X_TOLERANCE:
                continue

            # 必须由上下两行共同证明这里确实是同一个右侧多行 value run。
            if (
                abs(float(previous_bbox["x0"]) - right_x) > FORM_LABEL_VALUE_X_TOLERANCE
                or abs(float(following_bbox["x0"]) - right_x) > FORM_LABEL_VALUE_X_TOLERANCE
            ):
                continue

            label_height = max(
                1.0,
                float(left_bbox["bottom"]) - float(left_bbox["top"]),
            )
            max_gap = label_height * FORM_LABEL_MAX_VERTICAL_GAP_RATIO

            previous_gap = float(left_bbox["top"]) - float(previous_bbox["bottom"])
            following_gap = float(following_bbox["top"]) - float(left_bbox["bottom"])

            if previous_gap > max_gap or following_gap > max_gap:
                continue

            left_line = make_subline(line, left_words)
            right_line = make_subline(line, right_words)

            if left_line is None or right_line is None:
                continue

            output.extend([left_line, right_line])
            diagnostics.append(
                {
                    "text": left_text,
                    "source_line_index": index,
                    "value_x0": round(right_x, 4),
                    "reason": "inline_left_label_inside_multiline_value_run",
                }
            )
            split_applied = True
            break

        if not split_applied:
            output.append(line)

    return output, diagnostics


def reorder_multiline_form_labels(
    lines: list[dict[str, Any]],
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    """
    修复“左侧短 label 垂直居中、右侧 value 跨多行”造成的 y-sort 乱序。

    只用几何 + 标点：
    - label 短且以 : / ：结尾；
    - label 明显位于右侧 value 列左边；
    - label 前后都有 x0 对齐的 value line；
    - value run 纵向覆盖 label。

    不匹配具体字段名。
    """
    if len(lines) < 3:
        return lines, []

    working = [
        dict(line)
        for line in lines
    ]
    diagnostics: list[
        dict[str, Any]
    ] = []

    changed = True

    while changed:
        changed = False

        for index in range(
            1,
            len(working) - 1,
        ):
            label = working[index]
            label_text = clean_text(
                label.get("text")
            )
            label_bbox = label.get("bbox")

            if (
                not label_text
                or len(label_text)
                > FORM_LABEL_MAX_CHARS
                or not label_text.endswith(
                    (":", "：")
                )
                or not isinstance(
                    label_bbox,
                    dict,
                )
            ):
                continue

            previous = working[
                index - 1
            ]
            following = working[
                index + 1
            ]

            previous_bbox = previous.get(
                "bbox"
            )
            following_bbox = following.get(
                "bbox"
            )

            if (
                not isinstance(
                    previous_bbox,
                    dict,
                )
                or not isinstance(
                    following_bbox,
                    dict,
                )
            ):
                continue

            right_x = (
                float(
                    previous_bbox["x0"]
                )
                + float(
                    following_bbox["x0"]
                )
            ) / 2.0

            if (
                abs(
                    float(
                        previous_bbox["x0"]
                    )
                    - float(
                        following_bbox["x0"]
                    )
                )
                > FORM_LABEL_VALUE_X_TOLERANCE
            ):
                continue

            if (
                right_x
                - float(
                    label_bbox["x0"]
                )
                < FORM_LABEL_MIN_X_SHIFT
            ):
                continue

            if (
                float(
                    label_bbox["x1"]
                )
                > right_x
                + FORM_LABEL_VALUE_X_TOLERANCE
            ):
                continue

            label_height = max(
                1.0,
                float(
                    label_bbox["bottom"]
                )
                - float(
                    label_bbox["top"]
                ),
            )
            max_gap = (
                label_height
                * FORM_LABEL_MAX_VERTICAL_GAP_RATIO
            )

            previous_gap = (
                float(
                    label_bbox["top"]
                )
                - float(
                    previous_bbox["bottom"]
                )
            )
            following_gap = (
                float(
                    following_bbox["top"]
                )
                - float(
                    label_bbox["bottom"]
                )
            )

            if (
                previous_gap > max_gap
                or following_gap > max_gap
            ):
                continue

            # 向前扩展同一右侧 value run。
            run_start = index - 1

            while run_start > 0:
                candidate = working[
                    run_start - 1
                ]
                current = working[
                    run_start
                ]
                candidate_bbox = (
                    candidate.get("bbox")
                )
                current_bbox = (
                    current.get("bbox")
                )

                if (
                    not isinstance(
                        candidate_bbox,
                        dict,
                    )
                    or not isinstance(
                        current_bbox,
                        dict,
                    )
                ):
                    break

                if (
                    abs(
                        float(
                            candidate_bbox["x0"]
                        )
                        - right_x
                    )
                    > FORM_LABEL_VALUE_X_TOLERANCE
                ):
                    break

                gap = (
                    float(
                        current_bbox["top"]
                    )
                    - float(
                        candidate_bbox["bottom"]
                    )
                )

                if gap > max_gap:
                    break

                run_start -= 1

            moved = working.pop(
                index
            )
            working.insert(
                run_start,
                moved,
            )

            diagnostics.append(
                {
                    "text":
                        label_text,
                    "from_index":
                        index,
                    "to_index":
                        run_start,
                    "value_x0":
                        round(
                            right_x,
                            4,
                        ),
                    "reason":
                        "left_label_vertically_centered_across_multiline_value",
                }
            )

            changed = True
            break

    return (
        working,
        diagnostics,
    )
