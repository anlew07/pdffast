"""将进程内的服务商结果转换为 CanonicalPrediction 的运行时适配器。"""

from __future__ import annotations

import json
import hashlib
from pathlib import Path
from typing import Any, Callable, Mapping

from ..base import RawProviderResult
from ..normalization import normalize_prediction
from ..runtime.registry import ProviderNormalizer


def _wire_value(value: Any) -> Any:
    """在内存中构造兼容旧版 JSON 的数据结构，无需重新读取产物。"""
    if isinstance(value, dict):
        def key_text(key: Any) -> str:
            if isinstance(key, str):
                return key
            if key is None:
                return "null"
            if key is True:
                return "true"
            if key is False:
                return "false"
            if isinstance(key, (int, float)):
                return str(key)
            raise TypeError(f"unsupported raw-result JSON key: {type(key).__name__}")

        return {key_text(key): _wire_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_wire_value(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _runtime_manifest(raw: RawProviderResult, task: dict[str, Any], result_path: Path) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    task_id = str(task.get("task_id") or raw.task_id)
    manifest_task = dict(task)
    manifest_task["task_id"] = task_id
    manifest = {
        "name": "provider_benchmark",
        "selected_task_count": 1,
        "selection": {"requested_providers": [raw.provider]},
        "selected_tasks": [manifest_task],
        "runtime_adapter": True,
        "runtime_result": str(result_path),
    }
    return manifest, {task_id: manifest_task}


def normalize_runtime_result(
    raw: RawProviderResult,
    task: dict[str, Any],
    *,
    result_path: Path,
    manifest_path: Path,
    plugin_normalizer_paths: Mapping[str, str] | None = None,
    normalizer_resolver: Callable[[str], ProviderNormalizer] | None = None,
) -> dict[str, Any]:
    """按传输无关的方式将实时服务商结果规范化。"""
    normalizer = normalizer_resolver(raw.provider) if normalizer_resolver is not None else None
    result_path = Path(result_path)
    manifest_path = Path(manifest_path)
    payload = raw.payload if isinstance(raw.payload, dict) else {"value": raw.payload}
    result = dict(payload)
    result.update(
        {
            # 离线规范化器使用锁定的原始结果契约，
            # 其中服务商元数据是含稳定 ``name`` 字段的对象。
            # 运行时的 ``RawProviderResult.provider`` 是字符串，
            # 因此在此处将传输格式转换为规范化器所需的结构。
            "provider": {
                "name": raw.provider,
                "kind": result.get("provider_kind"),
                "model_or_engine": result.get("model_or_engine"),
            },
            "task_id": raw.task_id,
            "status": raw.status,
            "markdown": raw.markdown,
            "elapsed_seconds": raw.elapsed_seconds,
            "warnings": list(raw.warnings),
        }
    )
    if raw.supplemental_evidence is not None:
        result["supplemental_evidence"] = raw.supplemental_evidence.to_dict()
    result_json = json.dumps(result, ensure_ascii=False, indent=2, default=str) + "\n"
    result_path.parent.mkdir(parents=True, exist_ok=True)
    result_path.write_text(result_json, encoding="utf-8")
    manifest, task_map = _runtime_manifest(raw, task, result_path)
    manifest_json = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(manifest_json, encoding="utf-8")
    prediction = normalize_prediction(
        manifest=manifest,
        manifest_path=manifest_path,
        task_map=task_map,
        provider=raw.provider,
        result_path=result_path,
        result_data=_wire_value(result),
        known_hashes={
            str(result_path): hashlib.sha256(result_json.encode("utf-8")).hexdigest(),
            str(manifest_path): hashlib.sha256(manifest_json.encode("utf-8")).hexdigest(),
        },
        plugin_normalizer_paths=plugin_normalizer_paths,
        normalizer=normalizer,
    )
    return prediction
