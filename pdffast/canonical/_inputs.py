"""加载并核对构建规范文档所需的输入。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Iterable, Mapping

from pdffast.fallback import predictions


def load_json(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"JSON 顶层必须是对象：{path}")
    return data


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_artifact_data(value: Mapping[str, Any], *, newline: bool = False) -> str:
    """对原生文本流、质量判定和能力声明写出的原始 JSON 字节计算哈希。"""
    encoded = json.dumps(value, ensure_ascii=False, indent=2)
    return hashlib.sha256((encoded + ("\n" if newline else "")).encode("utf-8")).hexdigest()


def nonempty_text(canonical: dict[str, Any] | None) -> str:
    if not isinstance(canonical, dict):
        return ""
    text = canonical.get("text") or {}
    if not isinstance(text, dict):
        return ""
    content = text.get("content")
    return str(content).strip() if content is not None else ""


def index_tasks(items: Iterable[Mapping[str, Any]], label: str) -> dict[str, Mapping[str, Any]]:
    indexed: dict[str, Mapping[str, Any]] = {}
    for item in items:
        task_id = item.get("task_id") if isinstance(item, Mapping) else None
        if (
            not isinstance(task_id, str) or not task_id.strip()
            or task_id in {".", ".."} or "/" in task_id or chr(92) in task_id
        ):
            raise ValueError(f"{label} 的 task_id 无效：{task_id!r}")
        if task_id in indexed:
            raise ValueError(f"{label} 存在重复 task_id：{task_id}")
        indexed[task_id] = item
    return indexed


def load_selection(
    selected_index: Mapping[str, Any],
    selected_dir: Path,
    selected_predictions: Iterable[Mapping[str, Any]] | None,
) -> tuple[dict[str, Mapping[str, Any]], dict[str, Mapping[str, Any]]]:
    items = selected_index.get("items")
    if not isinstance(items, list) or int(selected_index.get("task_count", -1)) != len(items):
        raise ValueError("selected-index 的 task_count 与任务列表不一致")
    index_by_id = index_tasks(items, "selected-index")
    if selected_predictions is not None:
        return index_by_id, index_tasks(selected_predictions, "selected prediction")
    return index_by_id, {task_id: load_json(selected_dir / f"{task_id}.json") for task_id in index_by_id}


def validate_inputs(
    native: Mapping[str, Any],
    qg: Mapping[str, Any],
    plan: Mapping[str, Any],
    selected_index: Mapping[str, Any],
    index_by_id: Mapping[str, Mapping[str, Any]],
    selected_wrappers: Mapping[str, Mapping[str, Any]],
) -> dict[str, Mapping[str, Any]]:
    source_files = {
        str(native.get("source_file") or ""),
        str(qg.get("source_file") or ""),
        str(plan.get("source_file") or ""),
        str(selected_index.get("source_file") or ""),
    }
    if len(source_files) != 1 or "" in source_files:
        raise ValueError(f"source_file 不一致：{source_files}")
    page_counts = {int(native.get("page_count", -1)), int(qg.get("page_count", -1)), int(plan.get("page_count", -1))}
    if len(page_counts) != 1 or -1 in page_counts:
        raise ValueError(f"page_count 不一致：{page_counts}")
    if native.get("artifact_role") != "native_parser_final_flow":
        raise ValueError("native-flow 必须是原生文本流 native_parser_final_flow")
    if native.get("final_llm_document") is not False:
        raise ValueError("native-flow.final_llm_document 预期为 false")
    if int(qg.get("stage", -1)) != 8 or qg.get("name") != "quality_gate":
        raise ValueError("quality-gate 不是质量判定产物 quality_gate")
    if int(plan.get("stage", -1)) != 9 or plan.get("artifact_role") != "fallback_provider_capability_plan":
        raise ValueError("provider-plan 不是回退能力计划 fallback_provider_capability_plan")
    if int(selected_index.get("stage", -1)) != 9 or str(selected_index.get("substage")) != "9.8":
        raise ValueError("selected-index 不是已选预测索引 selected_prediction_index")

    plan_tasks = plan.get("tasks")
    if not isinstance(plan_tasks, list):
        raise ValueError("provider-plan 缺少任务列表")
    plan_by_id = index_tasks(plan_tasks, "provider-plan")
    plan_ids, index_ids, wrapper_ids = set(plan_by_id), set(index_by_id), set(selected_wrappers)
    if plan_ids != index_ids or plan_ids != wrapper_ids:
        raise ValueError(
            "回退 task ids 不闭合："
            f"plan={len(plan_ids)} index={len(index_ids)} wrappers={len(wrapper_ids)} "
            f"plan-index={sorted(plan_ids-index_ids)[:5]} index-plan={sorted(index_ids-plan_ids)[:5]} "
            f"plan-wrapper={sorted(plan_ids-wrapper_ids)[:5]} wrapper-plan={sorted(wrapper_ids-plan_ids)[:5]}"
        )
    for tid, w in selected_wrappers.items():
        if str(w.get("task_id")) != tid:
            raise ValueError(f"selected wrapper task_id 不一致：{tid}")
        if w.get("ground_truth_used") is not False:
            raise ValueError(f"生产 selected prediction 不得使用 Ground Truth：{tid}")
        if bool(w.get("pipeline_failure")):
            # 规范文档可以表示处理失败，但遇到此情形必须显式报错。
            raise ValueError(f"已选预测包含执行失败：{tid}")
        ptask = plan_by_id[tid]
        index_item = index_by_id[tid]
        for key in ("selected_provider", "terminal_fallback_applied", "pipeline_failure", "selection_kind"):
            if key in index_item and index_item[key] != w.get(key):
                raise ValueError(f"selected-index 与预测包装不一致：{tid} field={key}")
        for key in ("task_type", "page_number", "source_id", "capability_route"):
            if w.get(key) != ptask.get(key):
                raise ValueError(f"task metadata 不一致：{tid} field={key} wrapper={w.get(key)} plan={ptask.get(key)}")
        terminal = bool(w.get("terminal_fallback_applied"))
        canonical = w.get("selected_canonical")
        visual = w.get("selection_kind") == "SOURCE_IMAGE"
        if visual and (terminal or not predictions.verified_source_image_selection(w, ptask)):
            raise ValueError(f"选中的图像缺少识别证据：{tid}")
        if terminal:
            if str(w.get("task_type")) != "REGION_FALLBACK":
                raise ValueError(f"仅 REGION 允许 terminal preserve：{tid}")
            if canonical is not None or w.get("selected_provider") is not None:
                raise ValueError(f"terminal preserve 不应有 selected canonical/provider：{tid}")
            if w.get("terminal_fallback_action") != "PRESERVE_SOURCE_REGION_UNRESOLVED":
                raise ValueError(f"terminal fallback action 非预期：{tid}")
        else:
            if not isinstance(canonical, dict):
                raise ValueError(f"非 terminal task 缺少 selected_canonical：{tid}")
            if not visual and not nonempty_text(canonical):
                raise ValueError(f"非 terminal task selected text 为空：{tid}")
            provider = canonical.get("provider")
            provider_name = provider.get("name") if isinstance(provider, Mapping) else provider
            if provider_name and provider_name != w.get("selected_provider"):
                raise ValueError(f"规范预测的 Provider 与 selected_provider 不一致：{tid}")
    return plan_by_id
