"""规范预测共享契约、输入与产物校验。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Mapping


VERSION = "0.8.2"
SCHEMA_VERSION = "1.1"


STATUS_MAP = {
    "SUCCESS": "SUCCESS",
    "SUCCESS_WITH_WARNINGS": "SUCCESS_WITH_WARNINGS",
    "FAILED": "ERROR",
    "ERROR": "ERROR",
    "TIMEOUT": "TIMEOUT",
}

AVAILABILITY_VALUES = {
    "AVAILABLE",
    "UNSUPPORTED",
    "NOT_EMITTED",
}


def load_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        value = json.load(f)
    if not isinstance(value, dict):
        raise ValueError(f"JSON root must be object: {path}")
    return value


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def source_sha256(path: Path, known_hashes: Mapping[str, str] | None = None) -> str:
    """使用运行时已有的即时产物字节，或计算回放文件的摘要。"""
    if known_hashes is not None and str(path) in known_hashes:
        return known_hashes[str(path)]
    return sha256_file(path)


def selected_task_map(
    manifest: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    tasks = manifest.get("selected_tasks")
    if not isinstance(tasks, list):
        raise ValueError("benchmark manifest missing selected_tasks[]")

    result: dict[str, dict[str, Any]] = {}
    for item in tasks:
        if not isinstance(item, dict):
            raise ValueError("selected_tasks item must be object")

        task_id = item.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            raise ValueError("selected_tasks item missing task_id")

        if task_id in result:
            raise ValueError(f"duplicate selected task_id: {task_id}")

        result[task_id] = item

    return result


def availability(
    availability_value: str,
    items: list[Any],
) -> dict[str, Any]:
    if availability_value not in AVAILABILITY_VALUES:
        raise ValueError(
            f"invalid availability={availability_value}"
        )

    return {
        "availability": availability_value,
        "items": items,
    }


def text_payload(
    status: str,
    content: Any,
    confidence: Any,
    *,
    raw_content: str | None = None,
    source_format: str = "plain_text",
) -> dict[str, Any]:
    # 空文本也可以是有效的 AVAILABLE 输出，
    # 尤其是在无文本区域。
    if status in {"SUCCESS", "SUCCESS_WITH_WARNINGS"} and isinstance(
        content, str
    ):
        return {
            "availability": "AVAILABLE",
            "content": content,
            "raw_content": (
                raw_content
                if isinstance(raw_content, str)
                else content
            ),
            "source_format": source_format,
            "confidence": (
                confidence
                if isinstance(confidence, (int, float))
                else None
            ),
        }

    return {
        "availability": "NOT_EMITTED",
        "content": "",
        "raw_content": (
            raw_content
            if isinstance(raw_content, str)
            else ""
        ),
        "source_format": source_format,
        "confidence": None,
    }


def validate_task_result(
    result: dict[str, Any],
    task_map: dict[str, dict[str, Any]],
    provider: str,
) -> dict[str, Any]:
    task_id = result.get("task_id")

    if not isinstance(task_id, str) or not task_id:
        raise ValueError("task result missing task_id")

    # 以本次执行清单为准，
    # 避免上一次 75 任务的 RapidOCR 运行或其他旧基准测试留下的文件
    # 混入当前开发评估。
    if task_id not in task_map:
        raise ValueError(
            f"{task_id}: task is NOT in "
            "manifest.selected_tasks; refusing stale/unselected result"
        )

    provider_obj = result.get("provider")
    if not isinstance(provider_obj, dict):
        raise ValueError(
            f"{task_id}: missing provider object"
        )

    if provider_obj.get("name") != provider:
        raise ValueError(
            f"{task_id}: provider mismatch: "
            f"result={provider_obj.get('name')!r}, "
            f"requested={provider!r}"
        )

    manifest_task = task_map[task_id]

    for key in (
        "task_type",
        "page_number",
        "source_id",
        "capability_route",
    ):
        a = result.get(key)
        b = manifest_task.get(key)

        if (
            a is not None
            and b is not None
            and a != b
        ):
            raise ValueError(
                f"{task_id}: task identity mismatch "
                f"for {key}: result={a!r}, manifest={b!r}"
            )

    return manifest_task


def validate_canonical(
    pred: dict[str, Any],
) -> None:
    required = [
        "task_id",
        "provider",
        "status",
        "text",
        "tables",
        "formulas",
        "reading_blocks",
        "relations",
        "source_artifacts",
    ]

    for key in required:
        if key not in pred:
            raise ValueError(
                f"canonical prediction missing {key}"
            )

    for key in (
        "tables",
        "formulas",
        "reading_blocks",
        "relations",
    ):
        obj = pred[key]

        if not isinstance(obj, dict):
            raise ValueError(
                f"{key} must be object"
            )

        if (
            obj.get("availability")
            not in AVAILABILITY_VALUES
        ):
            raise ValueError(
                f"{key}.availability invalid"
            )

        if not isinstance(
            obj.get("items"),
            list,
        ):
            raise ValueError(
                f"{key}.items must be list"
            )

    txt = pred["text"]

    if not isinstance(txt, dict):
        raise ValueError("text must be object")

    if (
        txt.get("availability")
        not in AVAILABILITY_VALUES
    ):
        raise ValueError(
            "text.availability invalid"
        )

    if not isinstance(
        txt.get("content"),
        str,
    ):
        raise ValueError(
            "text.content must be string"
        )

    if not isinstance(
        txt.get("raw_content"),
        str,
    ):
        raise ValueError(
            "text.raw_content must be string"
        )
