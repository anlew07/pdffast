"""
读取并校验页面快照和页面结构。

调用方已经持有输入对象时，可由入口直接使用这些对象。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .shared import clean_text


def load_json(
    path: Path,
) -> dict[str, Any]:
    with path.open(
        "r",
        encoding="utf-8",
    ) as file:
        value = json.load(file)

    if not isinstance(value, dict):
        raise ValueError(
            f"JSON 根节点必须是对象: {path}"
        )

    return value


def load_snapshot(
    path: Path,
) -> tuple[
    dict[str, Any],
    dict[int, dict[str, Any]],
]:
    """读取快照头和按物理页码索引的页面证据。"""
    meta: dict[str, Any] | None = None
    pages: dict[int, dict[str, Any]] = {}

    with path.open(
        "r",
        encoding="utf-8",
    ) as file:
        for line_number, line in enumerate(
            file,
            start=1,
        ):
            line = line.strip()

            if not line:
                continue

            value = json.loads(line)

            if not isinstance(value, dict):
                raise ValueError(
                    f"JSONL 第 {line_number} 行不是对象。"
                )

            record_type = value.get(
                "record_type"
            )

            if record_type == "meta":
                meta = value
                continue

            if record_type != "page":
                continue

            page_number = int(
                value["page_number"]
            )

            if page_number in pages:
                raise ValueError(
                    f"Raw Evidence 重复页面: {page_number}"
                )

            pages[page_number] = value

    if meta is None:
        raise ValueError(
            "Raw Evidence JSONL 缺少 meta record。"
        )

    return meta, pages


def structure_page_index(
    structure: dict[str, Any],
) -> dict[int, dict[str, Any]]:
    result: dict[
        int,
        dict[str, Any],
    ] = {}

    for page in structure.get(
        "pages",
        [],
    ):
        if not isinstance(page, dict):
            continue

        page_number = int(
            page["page_number"]
        )

        result[page_number] = page

    return result


def validate_inputs(
    snapshot_meta: dict[str, Any],
    snapshot_pages: dict[int, dict[str, Any]],
    structure: dict[str, Any],
) -> str:
    """核对页面快照和页面结构是否对应同一份文档。"""
    source_file = clean_text(
        snapshot_meta.get(
            "source_file"
        )
    )

    structure_source = clean_text(
        structure.get(
            "source_file"
        )
    )

    if (
        source_file
        and structure_source
        and source_file
        != structure_source
    ):
        raise ValueError(
            "Raw Evidence 与 Page Structure source_file 不一致: "
            f"{source_file} != {structure_source}"
        )

    page_count = int(
        structure.get(
            "page_count",
            len(snapshot_pages),
        )
    )

    expected = set(
        range(
            1,
            page_count + 1,
        )
    )

    if set(snapshot_pages) != expected:
        raise ValueError(
            "Raw Evidence 页面不是完整连续的 1..page_count。"
        )

    structure_pages = structure_page_index(
        structure
    )

    if set(structure_pages) != expected:
        raise ValueError(
            "Page Structure 页面不是完整连续的 1..page_count。"
        )

    return (
        source_file
        or structure_source
        or "unknown.pdf"
    )
