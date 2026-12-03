"""
把表格恢复结果物化为文本流记录的行、显示文本及来源证据。

结合来源单元格位置清理已确认的噪声，并利用几何和文本证据识别重复正文。
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from .layout_containers import (
    LAYOUT_CONTAINER_MAX_COLUMNS,
    LAYOUT_CONTAINER_MAX_NONEMPTY_CELLS,
    LAYOUT_CONTAINER_MAX_ROWS,
    LAYOUT_CONTAINER_MIN_LONGEST_CELL_CHARS,
    LAYOUT_CONTAINER_MIN_LONGEST_SHARE,
    LAYOUT_CONTAINER_MIN_TOTAL_CHARS,
    LAYOUT_CONTAINER_SEMIFREE_ZONES,
    sequence_match_coverage,
)
from .paragraph_lines import layout_match_text
from .shared import (
    bbox_center,
    bbox_union,
    clean_text,
    normalize_bbox,
    point_inside_bbox,
)


TABLE_PARAGRAPH_MATCH_MIN_COVERAGE = 0.80


def recovered_table_page_map(
    stage5: dict[str, Any],
) -> dict[int, dict[str, Any]]:
    result: dict[int, dict[str, Any]] = {}

    for page in stage5.get("pages", []):
        if not isinstance(page, dict):
            continue

        try:
            page_number = int(page["page_number"])
        except (KeyError, TypeError, ValueError):
            continue

        result[page_number] = page

    return result


def recovered_page_tables(
    page: dict[str, Any],
) -> list[dict[str, Any]]:
    return [
        item
        for item in page.get("items", [])
        if isinstance(item, dict)
        and item.get("type") == "table"
    ]


def recovered_table_owned_word_indices(
    stage5: dict[str, Any],
) -> dict[int, set[int]]:
    """
    收集表格恢复已明确归入单元格的页面快照词。

    相关证据由表格恢复从 v0.3.9 起输出，用于表格下缘溢出内容。
    不做文本相似度、不按页码/字符串特判。
    """
    result: dict[int, set[int]] = defaultdict(set)

    for recovery in stage5.get(
        "table_boundary_overflow_recoveries",
        [],
    ):
        if not isinstance(recovery, dict):
            continue

        try:
            page_number = int(recovery.get("page_number"))
        except (TypeError, ValueError):
            continue

        for value in recovery.get("source_word_indices", []):
            if isinstance(value, int) and value >= 0:
                result[page_number].add(value)

    # 从表格恢复 v0.4.0 起，无线框表格也记录原生词归属。
    for page in stage5.get("pages", []):
        if not isinstance(page, dict):
            continue
        try:
            page_number = int(page.get("page_number"))
        except (TypeError, ValueError):
            continue

        for item in page.get("items", []):
            if not isinstance(item, dict):
                continue
            if item.get("type") != "table":
                continue
            if item.get("table_origin") != "stage4_gridless_table_candidate":
                continue
            for value in item.get("source_word_indices", []):
                if isinstance(value, int) and value >= 0:
                    result[page_number].add(value)

    return result



def materialized_table_owned_word_indices(
    normalized: dict[str, Any],
    snapshot_pages: dict[int, dict[str, Any]],
    noise_by_page: dict[int, list[dict[str, Any]]],
) -> dict[int, set[int]]:
    """
    为“最终确实可见且已经物化”的 native table 建立 raw-word ownership。

    这不是按 table bbox 把所有 word 粗暴吞掉：
    1. 只接受 effective_visibility=visible 且 materialized 的 table_ref；
    2. raw word 的几何中心必须落在页面快照中对应的表格候选内；
    3. 若原始词与已确认噪声区域重叠，先仅从该 word 的
       文本副本中移除这些已确认 noise token；
    4. 去噪后的有效文本必须已经由最终 table_text 表达，纯噪声 word 则允许
       由“table + confirmed noise”共同解释；
    5. 依据几何和文本证据判断，保留页面快照的原始词。

    用途：解决 PDF 把“正文片段 + 斜向水印字符”合并进同一个 raw word 时，
    table 已正确物化正文，但 paragraph 仍残留一个去水印后的短片段的问题。
    """
    result: dict[int, set[int]] = defaultdict(set)

    records = normalized.get("records", [])
    if not isinstance(records, list):
        return {}

    for record in records:
        if not isinstance(record, dict):
            continue
        if record.get("record_type") != "table_ref":
            continue
        if str(record.get("effective_visibility") or "") != "visible":
            continue

        materialization = str(record.get("materialization_status") or "")
        if materialization not in {"materialized", "materialized_empty"}:
            continue

        table_text = str(record.get("table_text") or "")
        table_norm = layout_match_text(table_text)

        try:
            page_number = int(record.get("source_page"))
            table_index = int(record.get("source_table_index"))
        except (TypeError, ValueError):
            continue

        raw_page = snapshot_pages.get(page_number)
        if not isinstance(raw_page, dict):
            continue

        table_bbox = raw_table_bbox(
            snapshot_pages,
            page_number,
            table_index,
        )
        if table_bbox is None:
            continue

        raw_words = raw_page.get("words", [])
        if not isinstance(raw_words, list):
            continue

        page_noise = noise_by_page.get(page_number, [])

        for word_index, word in enumerate(raw_words):
            if not isinstance(word, dict):
                continue

            word_bbox = normalize_bbox(word)
            if word_bbox is None:
                continue

            center_x, center_y = bbox_center(word_bbox)
            if not point_inside_bbox(
                center_x,
                center_y,
                table_bbox,
                tolerance=0.0,
            ):
                continue

            raw_text = str(word.get("text") or "")
            if not raw_text:
                continue

            cleaned_text = raw_text
            overlapped_confirmed_noise = False

            for occurrence in page_noise:
                if not isinstance(occurrence, dict):
                    continue

                occurrence_bbox = normalize_bbox(occurrence.get("bbox"))
                token = str(occurrence.get("text") or "")

                if occurrence_bbox is None or not token:
                    continue

                if table_bbox_intersection_area(
                    word_bbox,
                    occurrence_bbox,
                ) <= 0:
                    continue

                cleaned_text, removed = remove_one_token(
                    cleaned_text,
                    token,
                )

                if removed:
                    overlapped_confirmed_noise = True

            cleaned_norm = layout_match_text(cleaned_text)

            # 纯噪声 word：由 confirmed noise + table geometry 解释。
            if not cleaned_norm and overlapped_confirmed_noise:
                result[page_number].add(word_index)
                continue

            if not cleaned_norm or not table_norm:
                continue

            represented = cleaned_norm in table_norm

            # 较长片段允许极保守的顺序覆盖兜底，避免 cell 内机械换行差异。
            if not represented and len(cleaned_norm) >= 4:
                represented = (
                    sequence_match_coverage(
                        cleaned_text,
                        table_text,
                    )
                    >= 0.95
                )

            if represented:
                result[page_number].add(word_index)

    return dict(result)

def paragraph_fully_owned_by_recovered_table(
    record: dict[str, Any],
    owned_by_page: dict[int, set[int]],
) -> tuple[bool, dict[str, Any]]:
    """
    仅当 paragraph 的所有带 provenance 的 physical fragments 都被
    表格恢复确认段落的词全部归入表格时，才排除该段落。

    partial overlap 一律不改文本，避免误删。
    """
    fragments = record.get("source_fragment_geometry", [])

    if not isinstance(fragments, list) or not fragments:
        return False, {}

    evidence: list[dict[str, Any]] = []
    saw_owned_words = False

    for fragment in fragments:
        if not isinstance(fragment, dict):
            return False, {}

        try:
            page_number = int(fragment.get("page_number"))
        except (TypeError, ValueError):
            return False, {}

        indices = [
            value
            for value in fragment.get("source_word_indices", [])
            if isinstance(value, int) and value >= 0
        ]

        if not indices:
            return False, {}

        owned = owned_by_page.get(page_number, set())
        covered = set(indices).issubset(owned)

        evidence.append(
            {
                "page_number": page_number,
                "source_word_indices": indices,
                "owned_word_count": sum(
                    1 for value in indices if value in owned
                ),
                "fully_covered": covered,
            }
        )

        if not covered:
            return False, {"fragments": evidence}

        saw_owned_words = True

    return saw_owned_words, {"fragments": evidence}


def suppress_confirmed_noise_table_residuals(
    normalized: dict[str, Any],
    snapshot_pages: dict[int, dict[str, Any]],
    noise_by_page: dict[int, list[dict[str, Any]]],
) -> int:
    """
    抑制一种非常窄、但通用的残余重复：

    PDF 可能把“真实表格正文片段 + 旋转水印字符”合并进同一个页面快照词。
    段落重建会根据已确认的水印字符几何，从段落文本中清理水印，
    但 raw-word bbox 仍可能被水印拉得很大，从而使常规 table word ownership 因几何中心偏移而漏命中。

    这里不按短文本、不按页码、不按固定字符删除。只有同时满足以下条件才 suppress：
    1. paragraph 是单页、仍 visible，且有明确 source_word_indices；
    2. 至少一个原始词确实按已确认的噪声证据清理过内容；
    3. 所有 source raw words 去除 confirmed noise 后拼接出的文本，与 paragraph 文本精确一致（仅忽略空白）；
    4. 同页存在 visible + materialized 的 table，paragraph 文本已经完整存在于 table_text；
    5. source raw words 与该 table bbox 有实际几何交集。

    这样只消除“已被表格表达的去水印残片”，不会把 table extraction 未覆盖的 native 事实静默删除。
    """
    tables_by_page: dict[int, list[dict[str, Any]]] = defaultdict(list)

    for record in normalized.get("records", []):
        if not isinstance(record, dict):
            continue
        if record.get("record_type") != "table_ref":
            continue
        if str(record.get("effective_visibility") or "") != "visible":
            continue
        if str(record.get("materialization_status") or "") not in {
            "materialized",
            "materialized_empty",
        }:
            continue
        if not str(record.get("table_text") or "").strip():
            continue
        try:
            page_number = int(record.get("source_page"))
        except (TypeError, ValueError):
            continue
        tables_by_page[page_number].append(record)

    suppressed = 0

    for record in normalized.get("records", []):
        if not isinstance(record, dict):
            continue
        if record.get("record_type") != "paragraph":
            continue
        if str(record.get("effective_visibility") or "visible") != "visible":
            continue

        source_pages = [
            int(value)
            for value in record.get("source_pages", [])
            if isinstance(value, int)
        ]
        if len(source_pages) != 1:
            continue

        page_number = source_pages[0]
        page_tables = tables_by_page.get(page_number, [])
        if not page_tables:
            continue

        paragraph_text = str(record.get("text") or "")
        paragraph_norm = layout_match_text(paragraph_text)
        if not paragraph_norm:
            continue

        fragments = record.get("source_fragment_geometry", [])
        if not isinstance(fragments, list) or not fragments:
            continue

        indices: list[int] = []
        for fragment in fragments:
            if not isinstance(fragment, dict):
                indices = []
                break
            try:
                fragment_page = int(fragment.get("page_number"))
            except (TypeError, ValueError):
                indices = []
                break
            if fragment_page != page_number:
                indices = []
                break
            values = [
                value
                for value in fragment.get("source_word_indices", [])
                if isinstance(value, int) and value >= 0
            ]
            if not values:
                indices = []
                break
            indices.extend(values)

        if not indices:
            # 兼容旧 record：单页 paragraph 顶层可能仍保留 provenance。
            indices = [
                value
                for value in record.get("source_word_indices", [])
                if isinstance(value, int) and value >= 0
            ]

        if not indices:
            continue

        # 去重但保留原 provenance 顺序。
        ordered_indices: list[int] = []
        seen_indices: set[int] = set()
        for value in indices:
            if value in seen_indices:
                continue
            seen_indices.add(value)
            ordered_indices.append(value)

        raw_page = snapshot_pages.get(page_number)
        if not isinstance(raw_page, dict):
            continue
        raw_words = raw_page.get("words", [])
        if not isinstance(raw_words, list):
            continue

        cleaned_parts: list[str] = []
        word_bboxes: list[dict[str, float]] = []
        removed_noise_evidence: list[dict[str, Any]] = []
        provenance_valid = True

        for word_index in ordered_indices:
            if not (0 <= word_index < len(raw_words)):
                provenance_valid = False
                break
            word = raw_words[word_index]
            if not isinstance(word, dict):
                provenance_valid = False
                break

            word_bbox = normalize_bbox(word)
            if word_bbox is None:
                provenance_valid = False
                break
            word_bboxes.append(word_bbox)

            cleaned_text = str(word.get("text") or "")
            removed_for_word: list[str] = []

            for occurrence in noise_by_page.get(page_number, []):
                if not isinstance(occurrence, dict):
                    continue
                occurrence_bbox = normalize_bbox(occurrence.get("bbox"))
                token = str(occurrence.get("text") or "")
                if occurrence_bbox is None or not token:
                    continue
                if table_bbox_intersection_area(word_bbox, occurrence_bbox) <= 0:
                    continue

                cleaned_text, removed = remove_one_token(
                    cleaned_text,
                    token,
                )
                if removed:
                    removed_for_word.append(token)

            if removed_for_word:
                removed_noise_evidence.append(
                    {
                        "source_word_index": word_index,
                        "removed_tokens": removed_for_word,
                    }
                )

            cleaned_parts.append(cleaned_text)

        if not provenance_valid or not removed_noise_evidence:
            continue

        cleaned_norm = layout_match_text("".join(cleaned_parts))
        if cleaned_norm != paragraph_norm:
            continue

        matched_table: dict[str, Any] | None = None

        for table in page_tables:
            table_text = str(table.get("table_text") or "")
            table_norm = layout_match_text(table_text)
            if paragraph_norm not in table_norm:
                continue

            table_bbox = normalize_bbox(table.get("bbox"))
            if table_bbox is None:
                try:
                    table_index = int(table.get("source_table_index"))
                except (TypeError, ValueError):
                    table_index = -1
                if table_index >= 0:
                    table_bbox = raw_table_bbox(
                        snapshot_pages,
                        page_number,
                        table_index,
                    )

            if table_bbox is None:
                continue

            if not all(
                table_bbox_intersection_area(word_bbox, table_bbox) > 0
                for word_bbox in word_bboxes
            ):
                continue

            matched_table = table
            break

        if matched_table is None:
            continue

        record["effective_visibility"] = (
            "suppressed_confirmed_noise_table_residual"
        )
        record["suppression_reason"] = (
            "confirmed_noise_stripped_source_words_exactly_match_paragraph_and_are_already_represented_by_materialized_table"
        )
        record["suppression_evidence"] = {
            "source_page": page_number,
            "source_word_indices": ordered_indices,
            "removed_confirmed_noise": removed_noise_evidence,
            "materialized_table_record_id": matched_table.get("record_id"),
            "source_table_index": matched_table.get("source_table_index"),
            "paragraph_text_match": "exact_after_whitespace_normalization",
            "table_text_contains_paragraph": True,
            "source_words_intersect_table": True,
        }
        suppressed += 1

    return suppressed

def raw_table(
    snapshot_pages: dict[int, dict[str, Any]],
    page_number: int,
    table_index: int,
) -> dict[str, Any] | None:
    page = snapshot_pages.get(page_number)

    if not isinstance(page, dict):
        return None

    for table in page.get("table_candidates", []):
        if not isinstance(table, dict):
            continue

        try:
            current_index = int(table.get("table_index", -1))
        except (TypeError, ValueError):
            continue

        if current_index == int(table_index):
            return table

    return None


def raw_table_bbox(
    snapshot_pages: dict[int, dict[str, Any]],
    page_number: int,
    table_index: int,
) -> dict[str, float] | None:
    table = raw_table(
        snapshot_pages,
        page_number,
        table_index,
    )

    if not isinstance(table, dict):
        return None

    direct = normalize_bbox(table.get("bbox"))
    if direct is not None:
        return direct

    cells: list[dict[str, float]] = []

    for row in table.get("rows", []):
        if not isinstance(row, dict):
            continue

        for cell in row.get("cells", []):
            bbox = normalize_bbox(cell) if isinstance(cell, dict) else None
            if bbox is not None:
                cells.append(bbox)

    return bbox_union(cells)


def bbox_overlap_over_smaller(
    a: dict[str, float],
    b: dict[str, float],
) -> float:
    x0 = max(a["x0"], b["x0"])
    top = max(a["top"], b["top"])
    x1 = min(a["x1"], b["x1"])
    bottom = min(a["bottom"], b["bottom"])

    if x1 <= x0 or bottom <= top:
        return 0.0

    intersection = (x1 - x0) * (bottom - top)
    area_a = max(0.0, (a["x1"] - a["x0"]) * (a["bottom"] - a["top"]))
    area_b = max(0.0, (b["x1"] - b["x0"]) * (b["bottom"] - b["top"]))
    denominator = min(area_a, area_b)

    return intersection / denominator if denominator > 0 else 0.0


def resolve_table_ref_index(
    record: dict[str, Any],
    physical_tables: list[dict[str, Any]],
    consumed: set[int],
    snapshot_pages: dict[int, dict[str, Any]],
    page_number: int,
) -> int | None:
    available: dict[int, dict[str, Any]] = {}

    for item in physical_tables:
        try:
            table_index = int(item.get("table_index"))
        except (TypeError, ValueError):
            continue

        if table_index in consumed:
            continue

        available[table_index] = item

    explicit = record.get("source_table_index")

    try:
        explicit_index = int(explicit)
    except (TypeError, ValueError):
        explicit_index = None

    if explicit_index is not None and explicit_index in available:
        return explicit_index

    ref_bbox = normalize_bbox(record.get("bbox"))

    if ref_bbox is not None:
        scored: list[tuple[float, int]] = []

        for table_index in available:
            table_bbox = raw_table_bbox(
                snapshot_pages,
                page_number,
                table_index,
            )

            if table_bbox is None:
                continue

            score = bbox_overlap_over_smaller(
                ref_bbox,
                table_bbox,
            )

            if score > 0:
                scored.append((score, table_index))

        if scored:
            scored.sort(reverse=True)
            if scored[0][0] >= 0.60:
                return scored[0][1]

    return next(iter(available), None)


def raw_row_cell_bboxes(
    snapshot_pages: dict[int, dict[str, Any]],
    page_number: int,
    table_index: int,
    row_index: int,
) -> list[dict[str, float] | None]:
    table = raw_table(
        snapshot_pages,
        page_number,
        table_index,
    )

    if not isinstance(table, dict):
        return []

    rows = table.get("rows", [])

    if not isinstance(rows, list) or not (0 <= row_index < len(rows)):
        return []

    row = rows[row_index]

    if not isinstance(row, dict):
        return []

    result: list[dict[str, float] | None] = []

    for cell in row.get("cells", []):
        result.append(
            normalize_bbox(cell)
            if isinstance(cell, dict)
            else None
        )

    return result


def locate_noise_occurrence_source_cell(
    occurrence_bbox: dict[str, float],
    cell_bboxes: list[dict[str, float] | None],
) -> int | None:
    center_x, center_y = bbox_center(occurrence_bbox)
    exact: list[int] = []

    for index, cell_bbox in enumerate(cell_bboxes):
        if cell_bbox is None:
            continue

        if point_inside_bbox(
            center_x,
            center_y,
            cell_bbox,
            tolerance=0.0,
        ):
            exact.append(index)

    if len(exact) == 1:
        return exact[0]

    candidates = exact

    if not candidates:
        candidates = []

        for index, cell_bbox in enumerate(cell_bboxes):
            if cell_bbox is None:
                continue

            if point_inside_bbox(
                center_x,
                center_y,
                cell_bbox,
                tolerance=0.25,
            ):
                candidates.append(index)

    if not candidates:
        return None

    def distance_to_cell_center(index: int) -> float:
        cell_bbox = cell_bboxes[index]
        assert cell_bbox is not None
        cx, cy = bbox_center(cell_bbox)
        return (cx - center_x) ** 2 + (cy - center_y) ** 2

    return min(candidates, key=distance_to_cell_center)


def removable_noise_occurrences(
    noise_result: dict[str, Any],
) -> dict[int, list[dict[str, Any]]]:
    result: dict[int, list[dict[str, Any]]] = defaultdict(list)

    for candidate in noise_result.get("noise_candidates", []):
        if not isinstance(candidate, dict):
            continue

        if candidate.get("action") != "auto_remove":
            continue

        for occurrence in candidate.get("occurrences", []):
            if not isinstance(occurrence, dict):
                continue

            page_number = occurrence.get("page_number")
            bbox = normalize_bbox(occurrence.get("bbox"))
            token = clean_text(
                occurrence.get("text")
                or candidate.get("text")
            )

            if not isinstance(page_number, int) or bbox is None or not token:
                continue

            result[page_number].append(
                {
                    "text": token,
                    "bbox": bbox,
                    "candidate_id": candidate.get("candidate_id"),
                    "candidate_type": candidate.get("type"),
                }
            )

    return dict(result)


def removable_tokens_by_output_column(
    row_source: dict[str, Any] | None,
    snapshot_pages: dict[int, dict[str, Any]],
    noise_by_page: dict[int, list[dict[str, Any]]],
) -> dict[int, list[str]]:
    result: dict[int, list[str]] = defaultdict(list)

    if not isinstance(row_source, dict):
        return {}

    # 无线框表格从表格恢复 v0.4.0 起记录单元格的原生词归属
    # 按词归属将已确认的噪声映射回输出列。
    direct_cells = row_source.get("direct_cell_source_word_indices")
    if isinstance(direct_cells, list):
        try:
            direct_page = int(row_source.get("start_page"))
        except (TypeError, ValueError):
            direct_page = -1

        raw_page = snapshot_pages.get(direct_page, {})
        raw_words = raw_page.get("words", []) if isinstance(raw_page, dict) else []

        for col_index, raw_indices in enumerate(direct_cells):
            if not isinstance(raw_indices, list):
                continue

            word_bboxes: list[dict[str, float]] = []
            for value in raw_indices:
                if not isinstance(value, int) or not (0 <= value < len(raw_words)):
                    continue
                bbox = normalize_bbox(raw_words[value])
                if bbox is not None:
                    word_bboxes.append(bbox)

            if not word_bboxes:
                continue

            for occurrence in noise_by_page.get(direct_page, []):
                occurrence_bbox = normalize_bbox(occurrence.get("bbox"))
                if occurrence_bbox is None:
                    continue

                matched = False
                for word_bbox_value in word_bboxes:
                    x0 = max(occurrence_bbox["x0"], word_bbox_value["x0"])
                    y0 = max(occurrence_bbox["top"], word_bbox_value["top"])
                    x1 = min(occurrence_bbox["x1"], word_bbox_value["x1"])
                    y1 = min(occurrence_bbox["bottom"], word_bbox_value["bottom"])
                    if x1 > x0 and y1 > y0:
                        matched = True
                        break

                if matched:
                    token = str(occurrence.get("text") or "")
                    if token:
                        result[col_index].append(token)

        if result:
            return dict(result)

    source_map: dict[tuple[int, int, int, int], int] = {}

    for mapping in row_source.get("source_cell_mappings", []):
        if not isinstance(mapping, dict):
            continue

        try:
            key = (
                int(mapping["page_number"]),
                int(mapping["table_index"]),
                int(mapping["row_index"]),
                int(mapping["cell_index"]),
            )
            source_map[key] = int(mapping["logical_column_index"])
        except (KeyError, TypeError, ValueError):
            continue

    fragments = row_source.get("source_fragments", [])

    if not isinstance(fragments, list):
        return {}

    for fragment in fragments:
        if not isinstance(fragment, dict):
            continue

        try:
            page_number = int(fragment["page_number"])
            table_index = int(fragment["table_index"])
            row_index = int(fragment["row_index"])
        except (KeyError, TypeError, ValueError):
            continue

        cell_bboxes = raw_row_cell_bboxes(
            snapshot_pages,
            page_number,
            table_index,
            row_index,
        )

        for occurrence in noise_by_page.get(page_number, []):
            source_col = locate_noise_occurrence_source_cell(
                occurrence["bbox"],
                cell_bboxes,
            )

            if source_col is None:
                continue

            if row_source.get("merged"):
                output_col = source_map.get(
                    (
                        page_number,
                        table_index,
                        row_index,
                        source_col,
                    )
                )

                if output_col is None:
                    # merged row 不猜测 logical column。
                    continue
            else:
                output_col = source_col

            result[output_col].append(occurrence["text"])

    return dict(result)


def remove_one_token(
    value: str,
    token: str,
) -> tuple[str, bool]:
    if not value or not token:
        return value, False

    index = value.find(token)

    if index < 0:
        return value, False

    return (
        value[:index] + value[index + len(token):],
        True,
    )


def clean_table_row_noise(
    row: list[Any],
    row_source: dict[str, Any] | None,
    snapshot_pages: dict[int, dict[str, Any]],
    noise_by_page: dict[int, list[dict[str, Any]]],
) -> tuple[list[str], int]:
    cells = [
        "" if cell is None else str(cell)
        for cell in row
    ]

    tokens_by_col = removable_tokens_by_output_column(
        row_source,
        snapshot_pages,
        noise_by_page,
    )

    removed_count = 0

    for col_index, tokens in tokens_by_col.items():
        if not (0 <= col_index < len(cells)):
            continue

        for token in tokens:
            cells[col_index], removed = remove_one_token(
                cells[col_index],
                token,
            )

            if removed:
                removed_count += 1

    return cells, removed_count


def normalize_cell_display(value: Any) -> str:
    """
    把 cell 内的物理折行恢复成单行展示。

    不改字、不猜词；只避免机械折行制造新的空格：
    - 中文↔中文、中文↔数字/字母：不加空格；
    - 数字↔数字：不加空格（手机号/日期/编号常见）；
    - 英文字母↔英文字母：保留一个空格，避免英文单词粘连；
    - 行尾连字符：直接续接。
    """
    text = "" if value is None else str(value)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    parts = [
        part.strip()
        for part in text.split("\n")
        if part.strip()
    ]

    if not parts:
        return ""

    def is_cjk(char: str) -> bool:
        if not char:
            return False
        code = ord(char)
        return (
            0x3400 <= code <= 0x4DBF
            or 0x4E00 <= code <= 0x9FFF
            or 0xF900 <= code <= 0xFAFF
        )

    current = parts[0]

    for part in parts[1:]:
        previous = current[-1] if current else ""
        next_char = part[0] if part else ""

        if previous in "-‐‑‒–—":
            separator = ""
        elif previous.isdigit() and next_char.isdigit():
            separator = ""
        elif is_cjk(previous) or is_cjk(next_char):
            separator = ""
        elif previous.isascii() and previous.isalpha() and next_char.isascii() and next_char.isalpha():
            separator = " "
        else:
            separator = ""

        current += separator + part

    return current


def materialize_rows(
    rows: list[list[Any]],
    row_sources: list[dict[str, Any] | None],
    snapshot_pages: dict[int, dict[str, Any]],
    noise_by_page: dict[int, list[dict[str, Any]]],
) -> tuple[list[list[str]], str, int]:
    final_rows: list[list[str]] = []
    lines: list[str] = []
    removed_count = 0

    for index, row in enumerate(rows):
        source = row_sources[index] if index < len(row_sources) else None

        cleaned, current_removed = clean_table_row_noise(
            row,
            source,
            snapshot_pages,
            noise_by_page,
        )

        removed_count += current_removed

        cells = [
            normalize_cell_display(cell)
            for cell in cleaned
        ]

        # v0.3.0：不再删除行尾空 cell。
        # 尾部空 cell 可能对应真实列（例如“签名”列），删除会破坏后续矩阵表列对齐。
        if not any(cells):
            continue

        final_rows.append(cells)
        lines.append("\t".join(cells))

    return final_rows, "\n".join(lines), removed_count


def logical_table_by_fragment(
    stage5: dict[str, Any],
) -> dict[tuple[int, int], dict[str, Any]]:
    result: dict[tuple[int, int], dict[str, Any]] = {}

    for table in stage5.get("cross_page_logical_tables", []):
        if not isinstance(table, dict):
            continue

        for fragment in table.get("source_fragments", []):
            if not isinstance(fragment, dict):
                continue

            try:
                key = (
                    int(fragment["page_number"]),
                    int(fragment["table_index"]),
                )
            except (KeyError, TypeError, ValueError):
                continue

            result[key] = table

    return result


def logical_rows_starting_on_page(
    logical_table: dict[str, Any],
    page_number: int,
) -> tuple[list[list[Any]], list[dict[str, Any] | None]]:
    rows = logical_table.get("rows", [])
    row_sources = logical_table.get("row_sources", [])

    if not isinstance(rows, list):
        return [], []

    selected_rows: list[list[Any]] = []
    selected_sources: list[dict[str, Any] | None] = []

    for index, row in enumerate(rows):
        source = (
            row_sources[index]
            if isinstance(row_sources, list)
            and index < len(row_sources)
            else None
        )

        if not isinstance(source, dict):
            continue

        try:
            start_page = int(source.get("start_page"))
        except (TypeError, ValueError):
            continue

        if start_page != page_number:
            continue

        selected_rows.append(
            row if isinstance(row, list) else [row]
        )
        selected_sources.append(source)

    return selected_rows, selected_sources


def physical_row_sources(
    page_number: int,
    table_index: int,
    row_count: int,
    physical_table: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    direct_cells = (
        physical_table.get("cell_source_word_indices", [])
        if isinstance(physical_table, dict)
        else []
    )

    result: list[dict[str, Any]] = []

    for row_index in range(row_count):
        source: dict[str, Any] = {
            "start_page": page_number,
            "source_fragments": [
                {
                    "page_number": page_number,
                    "table_index": table_index,
                    "row_index": row_index,
                }
            ],
            "merged": False,
        }

        if (
            isinstance(physical_table, dict)
            and physical_table.get("table_origin")
            == "stage4_gridless_table_candidate"
            and isinstance(direct_cells, list)
            and row_index < len(direct_cells)
            and isinstance(direct_cells[row_index], list)
        ):
            source["source_kind"] = "gridless_native_words"
            source["direct_cell_source_word_indices"] = direct_cells[row_index]

        result.append(source)

    return result


def table_rows_text_features(
    rows: list[Any],
) -> dict[str, Any]:
    row_count = len(rows)
    max_columns = 0
    nonempty: list[str] = []

    for row in rows:
        if not isinstance(row, list):
            continue

        max_columns = max(max_columns, len(row))

        for cell in row:
            value = clean_text(cell)
            if value:
                nonempty.append(value)

    total_chars = sum(
        len(layout_match_text(value))
        for value in nonempty
    )

    longest_cell_chars = max(
        [
            len(layout_match_text(value))
            for value in nonempty
        ],
        default=0,
    )

    longest_share = (
        longest_cell_chars / total_chars
        if total_chars > 0
        else 0.0
    )

    return {
        "row_count": row_count,
        "max_columns": max_columns,
        "nonempty_cell_count": len(nonempty),
        "total_chars": total_chars,
        "longest_cell_chars": longest_cell_chars,
        "longest_cell_share": longest_share,
        "text_blob": "\n".join(nonempty),
    }


def table_already_represented_by_paragraphs(
    rows: list[Any],
    paragraph_texts: list[str],
    zone_type: str,
) -> tuple[bool, dict[str, Any]]:
    features = table_rows_text_features(rows)

    low_dimensional = (
        features["row_count"] <= LAYOUT_CONTAINER_MAX_ROWS
        and features["max_columns"] <= LAYOUT_CONTAINER_MAX_COLUMNS
        and features["nonempty_cell_count"] <= LAYOUT_CONTAINER_MAX_NONEMPTY_CELLS
    )

    prose_dominant = (
        features["total_chars"] >= LAYOUT_CONTAINER_MIN_TOTAL_CHARS
        and features["longest_cell_chars"] >= LAYOUT_CONTAINER_MIN_LONGEST_CELL_CHARS
        and features["longest_cell_share"] >= LAYOUT_CONTAINER_MIN_LONGEST_SHARE
    )

    one_dimensional = features["max_columns"] <= 1
    zone_support = zone_type in LAYOUT_CONTAINER_SEMIFREE_ZONES
    paragraph_blob = "\n".join(paragraph_texts)

    coverage = sequence_match_coverage(
        str(features["text_blob"]),
        paragraph_blob,
    )

    long_prose_duplicate = (
        low_dimensional
        and prose_dominant
        and (one_dimensional or zone_support)
        and coverage >= TABLE_PARAGRAPH_MATCH_MIN_COVERAGE
    )

    short_overlap_duplicate = (
        features["row_count"] <= 3
        and features["max_columns"] <= 1
        and features["nonempty_cell_count"] <= 3
        and features["total_chars"] > 0
        and coverage >= 0.98
    )

    duplicate = bool(
        long_prose_duplicate
        or short_overlap_duplicate
    )

    return duplicate, {
        "coverage": round(coverage, 4),
        "long_prose_duplicate": long_prose_duplicate,
        "short_overlap_duplicate": short_overlap_duplicate,
        "features": {
            key: value
            for key, value in features.items()
            if key != "text_blob"
        },
    }


# =============================================================================
# 表格展示、正文去重和页内记录排序
# =============================================================================

TABLE_MATRIX_MIN_ROWS = 3
TABLE_MATRIX_MIN_DENSE_RATIO = 0.70
TABLE_MATRIX_DENSE_OCCUPANCY = 0.65
TABLE_MATRIX_MAX_COLUMNS = 16
TABLE_HEADER_MIN_OCCUPANCY = 0.65
TABLE_HEADER_MAX_DIGIT_RATIO = 0.16
TABLE_HEADER_MAX_AVG_CELL_CHARS = 18.0
TABLE_HIERARCHY_MIN_SPARSE_LEADING_RATIO = 0.30

TABLE_DUPLICATE_MIN_TEXT_COVERAGE = 0.80
TABLE_DUPLICATE_MIN_GEOMETRY_OVERLAP = 0.10
TABLE_DUPLICATE_MIN_CHARS = 6
TABLE_DUPLICATE_MAX_PARAGRAPH_RUN = 4


def pad_row(
    row: list[Any],
    width: int,
) -> list[str]:
    values = [
        normalize_cell_display(value)
        for value in row
    ]

    if len(values) < width:
        values.extend(
            [""] * (width - len(values))
        )

    return values[:width]


def nonempty_count(
    row: list[Any],
) -> int:
    return sum(
        1
        for value in row
        if normalize_cell_display(value)
    )


def cell_digit_ratio(
    values: list[str],
) -> float:
    text = "".join(values)

    if not text:
        return 1.0

    digit_count = sum(
        1
        for char in text
        if char.isdigit()
    )

    return digit_count / len(text)


def header_like_score(
    row: list[Any],
    width: int,
) -> float:
    if width <= 1:
        return 0.0

    values = pad_row(
        row,
        width,
    )

    nonempty = [
        value
        for value in values
        if value
    ]

    if len(nonempty) < 2:
        return 0.0

    occupancy = len(nonempty) / width

    if occupancy < TABLE_HEADER_MIN_OCCUPANCY:
        return 0.0

    digit_ratio = cell_digit_ratio(
        nonempty
    )

    avg_chars = sum(
        len(value)
        for value in nonempty
    ) / len(nonempty)

    if digit_ratio > TABLE_HEADER_MAX_DIGIT_RATIO:
        return 0.0

    if avg_chars > TABLE_HEADER_MAX_AVG_CELL_CHARS:
        return 0.0

    short_ratio = sum(
        1
        for value in nonempty
        if len(value) <= 24
    ) / len(nonempty)

    return (
        0.55 * occupancy
        + 0.25 * (1.0 - min(1.0, digit_ratio / max(TABLE_HEADER_MAX_DIGIT_RATIO, 1e-6)))
        + 0.20 * short_ratio
    )


def table_display_profile(
    rows: list[list[str]],
) -> dict[str, Any]:
    if not rows:
        return {
            "row_count": 0,
            "max_columns": 0,
            "structural_row_count": 0,
            "dense_row_count": 0,
            "dense_ratio": 0.0,
            "matrix_candidate": False,
            "hierarchy_candidate": False,
        }

    max_columns = max(
        len(row)
        for row in rows
    )

    if max_columns <= 0:
        max_columns = 1

    structural_rows = []
    dense_rows = []
    sparse_leading_rows = 0

    for row in rows:
        padded = pad_row(
            row,
            max_columns,
        )

        nonempty_indices = [
            index
            for index, value in enumerate(padded)
            if value
        ]

        nonempty_count = len(nonempty_indices)

        if nonempty_count >= 2:
            structural_rows.append(row)

            occupancy = (
                nonempty_count
                / max_columns
            )

            if occupancy >= TABLE_MATRIX_DENSE_OCCUPANCY:
                dense_rows.append(row)

        if (
            max_columns >= 3
            and nonempty_indices
            and nonempty_indices[0] >= 1
        ):
            sparse_leading_rows += 1

    dense_ratio = (
        len(dense_rows)
        / len(structural_rows)
        if structural_rows
        else 0.0
    )

    matrix_candidate = bool(
        2 <= max_columns <= TABLE_MATRIX_MAX_COLUMNS
        and len(dense_rows) >= TABLE_MATRIX_MIN_ROWS
        and dense_ratio >= TABLE_MATRIX_MIN_DENSE_RATIO
    )

    first_header_score = header_like_score(
        rows[0],
        max_columns,
    )

    hierarchy_candidate = bool(
        3 <= max_columns <= 6
        and len(rows) >= 4
        and first_header_score > 0.0
        and (
            sparse_leading_rows
            / max(1, len(rows) - 1)
        ) >= TABLE_HIERARCHY_MIN_SPARSE_LEADING_RATIO
    )

    return {
        "row_count": len(rows),
        "max_columns": max_columns,
        "structural_row_count": len(structural_rows),
        "dense_row_count": len(dense_rows),
        "dense_ratio": round(dense_ratio, 4),
        "matrix_candidate": matrix_candidate,
        "hierarchy_candidate": hierarchy_candidate,
        "first_header_score": round(first_header_score, 4),
    }


def find_local_header(
    rows: list[list[str]],
    width: int,
) -> tuple[int | None, list[str] | None, float]:
    # 只在前 4 行寻找表头；前面允许存在“主要研究人员”这类表内标题行。
    best_index: int | None = None
    best_row: list[str] | None = None
    best_score = 0.0

    for index, row in enumerate(rows[:4]):
        score = header_like_score(
            row,
            width,
        )

        if score > best_score:
            best_index = index
            best_row = pad_row(
                row,
                width,
            )
            best_score = score

    if best_score < 0.72:
        return None, None, best_score

    return best_index, best_row, best_score


def find_prior_logical_header(
    logical_table: dict[str, Any] | None,
    page_number: int,
    width: int,
    snapshot_pages: dict[int, dict[str, Any]],
    noise_by_page: dict[int, list[dict[str, Any]]],
) -> tuple[list[str] | None, float]:
    if not isinstance(logical_table, dict):
        return None, 0.0

    rows = logical_table.get("rows", [])
    row_sources = logical_table.get("row_sources", [])

    if not isinstance(rows, list):
        return None, 0.0

    best_row: list[str] | None = None
    best_score = 0.0
    best_start_page = -1

    for index, row in enumerate(rows):
        if not isinstance(row, list):
            continue

        source = (
            row_sources[index]
            if isinstance(row_sources, list)
            and index < len(row_sources)
            and isinstance(row_sources[index], dict)
            else None
        )

        if not isinstance(source, dict):
            continue

        try:
            start_page = int(source.get("start_page"))
        except (TypeError, ValueError):
            continue

        if start_page >= page_number:
            continue

        cleaned, _ = clean_table_row_noise(
            row,
            source,
            snapshot_pages,
            noise_by_page,
        )

        values = [
            normalize_cell_display(value)
            for value in cleaned
        ]

        if len(values) != width:
            continue

        score = header_like_score(
            values,
            width,
        )

        if score < 0.80:
            continue

        if (
            start_page > best_start_page
            or (
                start_page == best_start_page
                and score > best_score
            )
        ):
            best_start_page = start_page
            best_score = score
            best_row = values

    return best_row, best_score


def escape_markdown_cell(
    value: str,
) -> str:
    return (
        value
        .replace("\\", "\\\\")
        .replace("|", "\\|")
        .strip()
    )


def render_markdown_table(
    rows: list[list[str]],
    header: list[str],
    local_header_index: int | None,
) -> str:
    width = len(header)

    preamble_rows: list[list[str]] = []
    data_rows: list[list[str]] = []

    if local_header_index is None:
        data_rows = rows
    else:
        preamble_rows = rows[:local_header_index]
        data_rows = rows[local_header_index + 1:]

    lines: list[str] = []

    for row in preamble_rows:
        values = [
            value
            for value in pad_row(row, width)
            if value
        ]

        if values:
            lines.append(" / ".join(values))
            lines.append("")

    header_cells = [
        escape_markdown_cell(value or f"列{index + 1}")
        for index, value in enumerate(
            pad_row(header, width)
        )
    ]

    lines.append(
        "| " + " | ".join(header_cells) + " |"
    )
    lines.append(
        "| " + " | ".join(["---"] * width) + " |"
    )

    for row in data_rows:
        cells = [
            escape_markdown_cell(value)
            for value in pad_row(row, width)
        ]

        if not any(cells):
            continue

        lines.append(
            "| " + " | ".join(cells) + " |"
        )

    return "\n".join(lines).strip()


def render_hierarchical_table(
    rows: list[list[str]],
    initial_context: list[str] | None = None,
) -> str:
    width = max(
        len(row)
        for row in rows
    )

    padded_rows = [
        pad_row(row, width)
        for row in rows
    ]

    header_index, _, _ = find_local_header(
        padded_rows,
        width,
    )

    start_index = (
        header_index + 1
        if header_index is not None
        else 0
    )

    context = [""] * max(0, width - 1)

    if isinstance(initial_context, list):
        for index, value in enumerate(
            initial_context[: len(context)]
        ):
            context[index] = normalize_cell_display(value)

    lines: list[str] = []

    for row in padded_rows[start_index:]:
        if width == 1:
            if row[0]:
                lines.append(row[0])
            continue

        value = row[-1]

        changed_index: int | None = None

        for index in range(width - 1):
            cell = row[index]

            if not cell:
                continue

            context[index] = cell
            changed_index = index

            # 上级发生变化后，旧的下级上下文不应继续继承。
            for clear_index in range(index + 1, width - 1):
                if row[clear_index]:
                    continue
                context[clear_index] = ""

        path = [
            item
            for item in context
            if item
        ]

        if value and path:
            lines.append(
                " > ".join(path)
                + "："
                + value
            )
        elif path and changed_index is not None:
            lines.append(
                " > ".join(path)
            )
        elif value:
            lines.append(value)

    return "\n".join(lines).strip()


def render_structured_form(
    rows: list[list[str]],
) -> str:
    lines: list[str] = []

    for row in rows:
        values = [
            (index, normalize_cell_display(value))
            for index, value in enumerate(row)
            if normalize_cell_display(value)
        ]

        if not values:
            continue

        if len(values) == 1:
            lines.append(values[0][1])
            continue

        # 高占用行更像“子表的一行”，保留同一行关系，不强行猜 key/value。
        width = max(1, len(row))
        occupancy = len(values) / width

        if len(values) >= 3 and occupancy >= 0.60:
            lines.append(
                " | ".join(value for _, value in values)
            )
            continue

        # 稀疏表单通常呈 label/value, label/value ... 交替。
        # 仅在非空 cell 为偶数时配对；否则保守保留顺序。
        if len(values) % 2 == 0:
            pairs = []

            for offset in range(0, len(values), 2):
                left = values[offset][1]
                right = values[offset + 1][1]
                pairs.append(f"{left}：{right}")

            lines.append("；".join(pairs))
            continue

        lines.append(
            " | ".join(value for _, value in values)
        )

    return "\n".join(lines).strip()


def logical_hierarchy_context(
    logical_table: dict[str, Any] | None,
    page_number: int,
    width: int,
    snapshot_pages: dict[int, dict[str, Any]],
    noise_by_page: dict[int, list[dict[str, Any]]],
) -> tuple[bool, list[str]]:
    """判断跨页 logical table 是否整体属于层级表，并恢复本页开始前的层级上下文。"""
    if not isinstance(logical_table, dict) or width < 3:
        return False, []

    rows = logical_table.get("rows", [])
    row_sources = logical_table.get("row_sources", [])

    if not isinstance(rows, list):
        return False, []

    cleaned_rows: list[list[str]] = []
    cleaned_sources: list[dict[str, Any] | None] = []

    for index, row in enumerate(rows):
        if not isinstance(row, list):
            continue

        source = (
            row_sources[index]
            if isinstance(row_sources, list)
            and index < len(row_sources)
            and isinstance(row_sources[index], dict)
            else None
        )

        cleaned, _ = clean_table_row_noise(
            row,
            source,
            snapshot_pages,
            noise_by_page,
        )

        values = [
            normalize_cell_display(value)
            for value in cleaned
        ]

        # schema 发生明显变化时，不拿不同宽度的 row 判断当前层级表。
        if len(values) != width:
            continue

        cleaned_rows.append(values)
        cleaned_sources.append(source)

    if not cleaned_rows:
        return False, []

    logical_profile = table_display_profile(
        cleaned_rows
    )

    if not logical_profile.get("hierarchy_candidate"):
        return False, []

    header_index, _, _ = find_local_header(
        cleaned_rows,
        width,
    )

    if header_index is None:
        return False, []

    context = [""] * (width - 1)

    for index, row in enumerate(cleaned_rows):
        if index <= header_index:
            continue

        source = cleaned_sources[index]

        if not isinstance(source, dict):
            continue

        try:
            start_page = int(source.get("start_page"))
        except (TypeError, ValueError):
            continue

        if start_page >= page_number:
            continue

        for col in range(width - 1):
            value = row[col]

            if not value:
                continue

            context[col] = value

            for clear_col in range(col + 1, width - 1):
                if row[clear_col]:
                    continue
                context[clear_col] = ""

    return True, context


def logical_matrix_context(
    logical_table: dict[str, Any] | None,
    width: int,
    snapshot_pages: dict[int, dict[str, Any]],
    noise_by_page: dict[int, list[dict[str, Any]]],
) -> tuple[bool, list[str] | None, float, dict[str, Any]]:
    """
    用整张 cross-page logical table 判断“它整体是不是规则矩阵表”。

    这样续页即使只有 1~2 行、物理页没有重复表头，也可以继承逻辑表表头
    输出合法 Markdown，而不是退化成 `6 | 2018 | ...` 结构文本。
    """
    if not isinstance(logical_table, dict) or width < 2:
        return False, None, 0.0, {}

    rows = logical_table.get("rows", [])
    row_sources = logical_table.get("row_sources", [])
    if not isinstance(rows, list):
        return False, None, 0.0, {}

    cleaned_rows: list[list[str]] = []
    for index, row in enumerate(rows):
        if not isinstance(row, list):
            continue
        source = (
            row_sources[index]
            if isinstance(row_sources, list)
            and index < len(row_sources)
            and isinstance(row_sources[index], dict)
            else None
        )
        cleaned, _ = clean_table_row_noise(
            row,
            source,
            snapshot_pages,
            noise_by_page,
        )
        values = [normalize_cell_display(value) for value in cleaned]
        if len(values) != width:
            continue
        cleaned_rows.append(values)

    if not cleaned_rows:
        return False, None, 0.0, {}

    profile = table_display_profile(cleaned_rows)
    if not profile.get("matrix_candidate"):
        return False, None, 0.0, profile

    _, header, score = find_local_header(cleaned_rows, width)
    if header is None:
        return False, None, score, profile

    return True, header, score, profile


def build_uniform_table_display(
    rows: list[list[str]],
    logical_table: dict[str, Any] | None,
    page_number: int,
    snapshot_pages: dict[int, dict[str, Any]],
    noise_by_page: dict[int, list[dict[str, Any]]],
) -> dict[str, Any]:
    profile = table_display_profile(
        rows
    )

    if not rows:
        return {
            "mode": "structured_text",
            "text": "",
            "diagnostics": profile,
        }

    width = int(
        profile.get("max_columns", 0)
        or 0
    )

    logical_hierarchy, hierarchy_context = (
        logical_hierarchy_context(
            logical_table,
            page_number,
            width,
            snapshot_pages,
            noise_by_page,
        )
    )

    if profile.get("hierarchy_candidate") or logical_hierarchy:
        diagnostics = dict(profile)
        diagnostics["logical_hierarchy"] = logical_hierarchy
        diagnostics["inherited_context"] = hierarchy_context

        return {
            "mode": "structured_hierarchy",
            "text": render_hierarchical_table(
                rows,
                hierarchy_context,
            ),
            "diagnostics": diagnostics,
        }

    logical_matrix, logical_header, logical_header_score, logical_matrix_profile = (
        logical_matrix_context(
            logical_table,
            width,
            snapshot_pages,
            noise_by_page,
        )
    )

    if (profile.get("matrix_candidate") or logical_matrix) and width >= 2:
        local_index, local_header, local_score = (
            find_local_header(
                rows,
                width,
            )
        )

        header = local_header
        propagated = False
        propagated_score = 0.0
        propagated_source = None

        if header is None:
            header, propagated_score = (
                find_prior_logical_header(
                    logical_table,
                    page_number,
                    width,
                    snapshot_pages,
                    noise_by_page,
                )
            )
            if header is not None:
                propagated = True
                propagated_source = "prior_logical_page"

        if header is None and logical_matrix and logical_header is not None:
            header = logical_header
            propagated = True
            propagated_score = logical_header_score
            propagated_source = "logical_table_canonical_header"

        if header is not None:
            diagnostics = dict(profile)
            diagnostics.update(
                {
                    "logical_matrix": logical_matrix,
                    "logical_matrix_profile": logical_matrix_profile,
                    "local_header_index": local_index,
                    "local_header_score": round(local_score, 4),
                    "propagated_header": propagated,
                    "propagated_header_source": propagated_source,
                    "propagated_header_score": round(propagated_score, 4),
                }
            )

            return {
                "mode": "markdown_table",
                "text": render_markdown_table(
                    rows,
                    header,
                    local_index,
                ),
                "diagnostics": diagnostics,
            }

    return {
        "mode": "structured_text",
        "text": render_structured_form(rows),
        "diagnostics": profile,
    }


def display_structural_width(
    row: list[str],
) -> int:
    """返回用于“显示层子表切分”的稳定列数；非结构行返回 0。"""
    if not isinstance(row, list) or len(row) < 2:
        return 0

    nonempty = sum(
        1
        for value in row
        if normalize_cell_display(value)
    )

    # 至少两个非空 cell 才把这一行当作二维表格结构证据。
    # 单 cell / 稀疏标题行只作为子表之间的文本分隔，不据此猜 schema。
    if nonempty < 2:
        return 0

    return len(row)


def split_mixed_schema_rows(
    rows: list[list[str]],
) -> list[dict[str, Any]]:
    """
    将同一物理 table block 中的多种 row schema 分成显示子段。

    典型来源：PDF 在一页中连续放置“科研项目表 + 论文表”，pdfplumber
    可能把它们包进同一个 table block。此时仍可使用表格恢复得到的逻辑表
    跨页 row/cell recovery，但 readable 层不能强迫所有 row 共用同一个表头。

    本函数只依据 row 的二维列数和连续性切分，不读取字段语义。
    """
    structural_widths = {
        width
        for row in rows
        if (width := display_structural_width(row)) >= 2
    }

    # 只有一种二维 schema 时保持原逻辑，避免影响层级表、表单和普通矩阵表。
    if len(structural_widths) <= 1:
        return [
            {
                "kind": "uniform",
                "width": (
                    next(iter(structural_widths))
                    if structural_widths
                    else 0
                ),
                "rows": rows,
            }
        ]

    segments: list[dict[str, Any]] = []
    current_rows: list[list[str]] = []
    current_kind: str | None = None
    current_width = 0

    def flush() -> None:
        nonlocal current_rows, current_kind, current_width
        if not current_rows:
            return
        segments.append(
            {
                "kind": current_kind or "text",
                "width": current_width,
                "rows": current_rows,
            }
        )
        current_rows = []
        current_kind = None
        current_width = 0

    for row in rows:
        width = display_structural_width(row)
        kind = "table" if width >= 2 else "text"

        if not current_rows:
            current_rows = [row]
            current_kind = kind
            current_width = width
            continue

        same_segment = (
            kind == current_kind
            and (
                kind == "text"
                or width == current_width
            )
        )

        if same_segment:
            current_rows.append(row)
            continue

        flush()
        current_rows = [row]
        current_kind = kind
        current_width = width

    flush()
    return segments


def build_table_display(
    rows: list[list[str]],
    logical_table: dict[str, Any] | None,
    page_number: int,
    snapshot_pages: dict[int, dict[str, Any]],
    noise_by_page: dict[int, list[dict[str, Any]]],
) -> dict[str, Any]:
    """
    v0.3.4：LLM-first 的保守表格序列化。

    目标不是尽量把所有表格都转成 Markdown，而是避免给下游模型制造
    “看起来很规整、实际列关系可能错误”的结构暗示。

    规则：
    - 表格恢复确认的跨页逻辑表：一律结构化文本，不做表头继承，
      不做 mixed-schema 子表拼接；机器层 rows/cells/provenance 仍完整保留。
    - 层级表：输出 structured_hierarchy。
    - 单页、规则矩阵、当前页自身存在高置信表头：才输出 Markdown table。
    - 其它表单、稀疏表、结构不确定表：输出 structured_text。

    不按 case/page/string 特判。
    """
    profile = table_display_profile(rows)

    if not rows:
        return {
            "mode": "structured_text",
            "text": "",
            "diagnostics": {
                **profile,
                "llm_first_policy": True,
            },
        }

    width = int(profile.get("max_columns", 0) or 0)

    # 跨页表格：不再为了 readable Markdown 做表头继承或 schema 修复。
    # 规范化 JSON 继续保留表格恢复得到的逻辑表，后续如果需要
    # 专门的表格视图，可以基于机器结构重新序列化，而无需重跑 PDF。
    if isinstance(logical_table, dict):
        logical_hierarchy, hierarchy_context = (
            logical_hierarchy_context(
                logical_table,
                page_number,
                width,
                snapshot_pages,
                noise_by_page,
            )
        )

        if profile.get("hierarchy_candidate") or logical_hierarchy:
            diagnostics = dict(profile)
            diagnostics.update(
                {
                    "llm_first_policy": True,
                    "cross_page_forced_structured": True,
                    "logical_hierarchy": logical_hierarchy,
                    "inherited_context": hierarchy_context,
                }
            )
            return {
                "mode": "structured_hierarchy",
                "text": render_hierarchical_table(
                    rows,
                    hierarchy_context,
                ),
                "diagnostics": diagnostics,
            }

        diagnostics = dict(profile)
        diagnostics.update(
            {
                "llm_first_policy": True,
                "cross_page_forced_structured": True,
                "header_inheritance_disabled": True,
                "mixed_schema_segmentation_disabled": True,
            }
        )
        return {
            "mode": "structured_text",
            "text": render_structured_form(rows),
            "diagnostics": diagnostics,
        }

    # 单页层级表继续保留“路径 > 指标：值”形式；这比 Markdown rowspan
    # 近似更稳定，也更适合下游 LLM。
    if profile.get("hierarchy_candidate"):
        diagnostics = dict(profile)
        diagnostics.update(
            {
                "llm_first_policy": True,
                "single_page_hierarchy": True,
            }
        )
        return {
            "mode": "structured_hierarchy",
            "text": render_hierarchical_table(rows),
            "diagnostics": diagnostics,
        }

    # 只有“本页自身就是规则矩阵 + 本页自身有可靠表头”才使用 Markdown。
    # 不从前页/全局 logical table 传播表头，因此不会把错误 schema 强加给当前页。
    if profile.get("matrix_candidate") and width >= 2:
        local_index, local_header, local_score = find_local_header(
            rows,
            width,
        )

        # 为降低误判，表头必须出现在前两行；后面的“像表头行”不用于
        # 把整块内容改写成 Markdown。
        if (
            local_header is not None
            and local_index is not None
            and local_index <= 1
            and local_score >= 0.80
        ):
            diagnostics = dict(profile)
            diagnostics.update(
                {
                    "llm_first_policy": True,
                    "single_page_markdown": True,
                    "local_header_index": local_index,
                    "local_header_score": round(local_score, 4),
                    "propagated_header": False,
                }
            )
            return {
                "mode": "markdown_table",
                "text": render_markdown_table(
                    rows,
                    local_header,
                    local_index,
                ),
                "diagnostics": diagnostics,
            }

    diagnostics = dict(profile)
    diagnostics.update(
        {
            "llm_first_policy": True,
            "fallback_reason": "not_safe_single_page_matrix",
        }
    )
    return {
        "mode": "structured_text",
        "text": render_structured_form(rows),
        "diagnostics": diagnostics,
    }


def table_bbox_intersection_area(
    first: dict[str, float],
    second: dict[str, float],
) -> float:
    x0 = max(first["x0"], second["x0"])
    top = max(first["top"], second["top"])
    x1 = min(first["x1"], second["x1"])
    bottom = min(first["bottom"], second["bottom"])

    if x1 <= x0 or bottom <= top:
        return 0.0

    return (x1 - x0) * (bottom - top)


def bbox_area_value(
    bbox: dict[str, float],
) -> float:
    return max(
        0.0,
        (bbox["x1"] - bbox["x0"])
        * (bbox["bottom"] - bbox["top"]),
    )


def suppress_table_duplicate_paragraph_runs(
    page_records: list[dict[str, Any]],
) -> int:
    tables = [
        record
        for record in page_records
        if record.get("record_type") == "table_ref"
        and str(record.get("effective_visibility") or "") == "visible"
        and str(record.get("table_text") or "").strip()
        and normalize_bbox(record.get("bbox")) is not None
    ]

    paragraphs = [
        record
        for record in page_records
        if record.get("record_type") == "paragraph"
        and str(record.get("effective_visibility") or "visible") == "visible"
        and str(record.get("text") or "").strip()
        and normalize_bbox(record.get("bbox")) is not None
    ]

    paragraphs.sort(
        key=lambda record: (
            normalize_bbox(record.get("bbox"))["top"],
            normalize_bbox(record.get("bbox"))["x0"],
        )
    )

    candidates: list[dict[str, Any]] = []

    for table in tables:
        table_bbox = normalize_bbox(table.get("bbox"))
        assert table_bbox is not None
        table_text = str(table.get("table_text") or "")

        for start in range(len(paragraphs)):
            run_records: list[dict[str, Any]] = []

            for end in range(
                start,
                min(
                    len(paragraphs),
                    start + TABLE_DUPLICATE_MAX_PARAGRAPH_RUN,
                ),
            ):
                run_records.append(
                    paragraphs[end]
                )

                bboxes = [
                    normalize_bbox(item.get("bbox"))
                    for item in run_records
                ]
                bboxes = [
                    bbox
                    for bbox in bboxes
                    if bbox is not None
                ]

                run_bbox = bbox_union(bboxes)

                if run_bbox is None:
                    continue

                overlap = bbox_overlap_over_smaller(
                    run_bbox,
                    table_bbox,
                )

                if overlap < TABLE_DUPLICATE_MIN_GEOMETRY_OVERLAP:
                    continue

                run_text = "\n".join(
                    str(item.get("text") or "")
                    for item in run_records
                )

                normalized_chars = len(
                    layout_match_text(run_text)
                )

                if normalized_chars < TABLE_DUPLICATE_MIN_CHARS:
                    continue

                coverage = sequence_match_coverage(
                    run_text,
                    table_text,
                )

                if coverage < TABLE_DUPLICATE_MIN_TEXT_COVERAGE:
                    continue

                candidates.append(
                    {
                        "coverage": coverage,
                        "overlap": overlap,
                        "normalized_chars": normalized_chars,
                        "matched_chars": coverage * normalized_chars,
                        "records": list(run_records),
                        "table_record_id": table.get("record_id"),
                    }
                )

    # 优先覆盖更多重复字符，而不是只追求单段 coverage=1.0。
    # 这样可处理“同一表格的尾部被重建为多个段落”的情况。
    candidates.sort(
        key=lambda item: (
            item["matched_chars"],
            len(item["records"]),
            item["coverage"],
            item["overlap"],
        ),
        reverse=True,
    )

    suppressed_ids: set[str] = set()
    suppressed_count = 0

    for candidate in candidates:
        ids = [
            str(record.get("record_id") or "")
            for record in candidate["records"]
        ]

        if not all(ids) or any(
            record_id in suppressed_ids
            for record_id in ids
        ):
            continue

        for record in candidate["records"]:
            record_id = str(record.get("record_id"))
            suppressed_ids.add(record_id)
            suppressed_count += 1
            record["effective_visibility"] = (
                "suppressed_table_overlap_duplicate"
            )
            record["suppression_reason"] = (
                "paragraph_text_already_materialized_by_overlapping_table"
            )
            record["suppression_evidence"] = {
                "table_record_id": candidate["table_record_id"],
                "text_coverage": round(candidate["coverage"], 4),
                "geometry_overlap": round(candidate["overlap"], 4),
            }

    return suppressed_count
