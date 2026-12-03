"""读取、校验并按页索引原生解析的上游产物。"""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from .evidence_common import clean_text, normalize_bbox


def load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"JSON 不存在: {path}")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"JSON 顶层不是 object: {path}")
    return value


def load_snapshot(path: Path) -> tuple[dict[str, Any], dict[int, dict[str, Any]]]:
    if not path.exists():
        raise FileNotFoundError(f"Snapshot 不存在: {path}")

    meta: dict[str, Any] | None = None
    pages: dict[int, dict[str, Any]] = {}

    with path.open("r", encoding="utf-8") as fh:
        for line_no, raw in enumerate(fh, start=1):
            raw = raw.strip()
            if not raw:
                continue
            try:
                item = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Snapshot 第 {line_no} 行 JSON 无效") from exc

            if not isinstance(item, dict):
                continue

            record_type = item.get("record_type")
            if record_type == "meta":
                if meta is not None:
                    raise ValueError("Snapshot 出现多个 meta record")
                meta = item
                continue

            if record_type == "page" or "page_number" in item:
                try:
                    page_number = int(item["page_number"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise ValueError(f"Snapshot 第 {line_no} 行缺少有效 page_number") from exc
                if page_number in pages:
                    raise ValueError(f"Snapshot 页面重复: {page_number}")
                pages[page_number] = item

    if meta is None:
        raise ValueError("Snapshot 缺少 meta record")

    return meta, pages


def index_pages(data: dict[str, Any], key: str = "pages") -> dict[int, dict[str, Any]]:
    result: dict[int, dict[str, Any]] = {}
    values = data.get(key, [])
    if not isinstance(values, list):
        return result
    for item in values:
        if not isinstance(item, dict):
            continue
        try:
            page_number = int(item["page_number"])
        except (KeyError, TypeError, ValueError):
            continue
        result[page_number] = item
    return result


def validate_final_flow_contract(normalized: dict[str, Any]) -> None:
    """校验文本流是否为已经完成表格物化的机器产物。"""
    if normalized.get("artifact_role") != "native_parser_final_flow":
        raise ValueError(
            "Stage7 需要 Stage6 最终机器结果：artifact_role 必须为 native_parser_final_flow"
        )

    finalization = normalized.get("stage66_table_finalization", {})
    if not isinstance(finalization, dict) or finalization.get("status") != "completed":
        raise ValueError(
            "Stage7 需要 Stage6.6 table finalization=completed；请先使用新版 Stage6 产物"
        )

    policy = normalized.get("text_policy", {})
    if not isinstance(policy, dict) or policy.get("readable_renderer_mutates_content") is not False:
        raise ValueError(
            "Stage6 final contract 无效：readable renderer 必须是纯展示层"
        )


def validate_inputs(
    snapshot_meta: dict[str, Any],
    snapshot_pages: dict[int, dict[str, Any]],
    inputs: dict[str, dict[str, Any]],
) -> tuple[str, int]:
    source_file = str(snapshot_meta.get("source_file") or "")
    if not source_file:
        raise ValueError("Snapshot meta 缺少 source_file")

    try:
        page_count = int(snapshot_meta["page_count"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Snapshot meta 缺少有效 page_count") from exc

    expected = set(range(1, page_count + 1))
    if set(snapshot_pages) != expected:
        raise ValueError(
            "Snapshot pages 不完整: "
            f"missing={sorted(expected - set(snapshot_pages))}, "
            f"extra={sorted(set(snapshot_pages) - expected)}"
        )

    for name, data in inputs.items():
        if not isinstance(data, dict):
            continue
        value = data.get("source_file")
        if value and str(value) != source_file:
            raise ValueError(f"{name} source_file 不一致: {value} != {source_file}")
        count = data.get("page_count")
        if count is not None:
            try:
                count_int = int(count)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{name} page_count 无效: {count}") from exc
            if count_int != page_count:
                raise ValueError(f"{name} page_count 不一致: {count_int} != {page_count}")

    return source_file, page_count


def index_page_structure_validation(structure: dict[str, Any]) -> dict[int, dict[str, Any]]:
    validation = structure.get("validation", {})
    if not isinstance(validation, dict):
        return {}
    return index_pages(validation)


def index_tables_by_page(stage5: dict[str, Any]) -> dict[int, set[int]]:
    result: dict[int, set[int]] = defaultdict(set)
    for page in stage5.get("pages", []):
        if not isinstance(page, dict):
            continue
        try:
            page_number = int(page["page_number"])
        except (KeyError, TypeError, ValueError):
            continue
        for item in page.get("items", []):
            if not isinstance(item, dict) or item.get("type") != "table":
                continue
            index = item.get("table_index")
            if isinstance(index, int):
                result[page_number].add(index)
    return result


def index_logical_tables(stage5: dict[str, Any]) -> dict[tuple[int, int], list[dict[str, Any]]]:
    result: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
    for logical in stage5.get("cross_page_logical_tables", []):
        if not isinstance(logical, dict):
            continue
        group_id = logical.get("group_id")
        partial_merge_count = int(logical.get("partial_merge_count", 0) or 0)
        for fragment in logical.get("source_fragments", []):
            if not isinstance(fragment, dict):
                continue
            try:
                key = (int(fragment["page_number"]), int(fragment["table_index"]))
            except (KeyError, TypeError, ValueError):
                continue
            result[key].append(
                {
                    "group_id": group_id,
                    "block_id": fragment.get("block_id"),
                    "partial_merge_count": partial_merge_count,
                    "source_pages": logical.get("source_pages", []),
                    "merged_row_count": logical.get("merged_row_count", 0),
                    "footer_removed_count": logical.get("footer_removed_count", 0),
                }
            )
    return result


def index_table_boundaries(stage5: dict[str, Any]) -> dict[int, list[dict[str, Any]]]:
    result: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for item in stage5.get("cross_page_boundary_results", []):
        if not isinstance(item, dict):
            continue
        pages: set[int] = set()
        for key in ("from", "to"):
            ref = item.get(key)
            if isinstance(ref, dict):
                try:
                    pages.add(int(ref["page_number"]))
                except (KeyError, TypeError, ValueError):
                    pass
        compact = {
            "relation": item.get("relation"),
            "status": item.get("status"),
            "from": item.get("from"),
            "to": item.get("to"),
        }
        for page_number in pages:
            result[page_number].append(compact)
    return result


def normalized_non_text_index(normalized: dict[str, Any]) -> tuple[dict[tuple[int, str], list[dict[str, Any]]], dict[tuple[int, int], list[dict[str, Any]]]]:
    by_block: dict[tuple[int, str], list[dict[str, Any]]] = defaultdict(list)
    by_table: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)

    for record in normalized.get("records", []):
        if not isinstance(record, dict):
            continue
        if record.get("record_type") == "paragraph":
            continue
        try:
            page_number = int(record["source_page"])
        except (KeyError, TypeError, ValueError):
            continue

        for block_key in ("block_id", "source_block_id"):
            block_id = record.get(block_key)
            if block_id:
                by_block[(page_number, str(block_id))].append(record)

        table_index = record.get("source_table_index")
        if isinstance(table_index, int):
            by_table[(page_number, table_index)].append(record)

    return by_block, by_table


def auto_remove_noise_occurrences(noise: dict[str, Any]) -> dict[int, list[dict[str, Any]]]:
    result: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for candidate in noise.get("noise_candidates", []):
        if not isinstance(candidate, dict) or candidate.get("action") != "auto_remove":
            continue
        for occurrence in candidate.get("occurrences", []):
            if not isinstance(occurrence, dict):
                continue
            try:
                page_number = int(occurrence["page_number"])
            except (KeyError, TypeError, ValueError):
                continue
            bbox = normalize_bbox(occurrence.get("bbox"))
            if bbox is None:
                continue
            result[page_number].append(
                {
                    "candidate_id": candidate.get("candidate_id"),
                    "type": candidate.get("type"),
                    "subtype": candidate.get("subtype"),
                    "text": clean_text(occurrence.get("text") or candidate.get("text")),
                    "bbox": bbox,
                }
            )
    return result


def reading_excluded_noise_regions(reading_page: dict[str, Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for item in reading_page.get("excluded_noise_blocks", []):
        if not isinstance(item, dict):
            continue
        bbox = normalize_bbox(item.get("bbox"))
        if bbox is None:
            continue
        result.append(
            {
                "bbox": bbox,
                "block_id": item.get("block_id"),
                "source_block_id": item.get("source_block_id"),
                "candidate_types": item.get("candidate_types", []),
                "source": "stage6.2_excluded_noise_block",
            }
        )
    return result


def page_table_evidence(page_number: int, stage5_boundary: dict[int, list[dict[str, Any]]], stage5_logical: dict[tuple[int, int], list[dict[str, Any]]]) -> dict[str, Any]:
    groups: dict[str, dict[str, Any]] = {}
    for (page, _table_index), memberships in stage5_logical.items():
        if page != page_number:
            continue
        for item in memberships:
            group_id = str(item.get("group_id") or "")
            if group_id:
                groups[group_id] = item
    boundaries = stage5_boundary.get(page_number, [])
    return {
        "logical_table_groups": list(groups.values()),
        "boundary_relations": boundaries,
        "boundary_relation_count": len(boundaries),
    }
