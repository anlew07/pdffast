"""从选中预测包装中恢复各次尝试的规范预测。"""

from __future__ import annotations

from typing import Any


def resolve_attempt_canonicals(prediction: dict[str, Any]) -> list[dict[str, Any]]:
    """校验完整或精简包装，按尝试顺序返回规范预测。"""
    task_id = prediction.get("task_id")
    attempts = prediction.get("attempts")
    if not isinstance(task_id, str) or not task_id or not isinstance(attempts, list) or not attempts:
        raise ValueError("selected prediction lacks a valid task identity or attempts")
    if "selected_canonical" not in prediction or "selected_provider" not in prediction:
        raise ValueError(f"{task_id} missing selected prediction fields")
    selected = prediction["selected_canonical"]
    selected_provider = prediction["selected_provider"]
    if selected_provider is None and selected is not None:
        raise ValueError(f"{task_id} has a selected canonical without a selected provider")
    if "canonical_prediction" in prediction and prediction["canonical_prediction"] != selected:
        raise ValueError(f"{task_id} legacy canonical prediction differs from selected_canonical")

    canonicals = []
    for position, attempt in enumerate(attempts):
        accepted = selected_provider is not None and position == len(attempts) - 1
        if not isinstance(attempt, dict) or attempt.get("accepted") is not accepted:
            raise ValueError(f"{task_id} selected prediction disagrees with acceptance")
        name = attempt.get("provider")
        if accepted:
            # 精简模式省略该键，完整模式下显式 null 或不同副本均视为错误。
            canonical = attempt.get("canonical", selected)
            if name != selected_provider or canonical != selected:
                raise ValueError(f"{task_id} accepted canonical differs from the selected prediction")
        else:
            canonical = attempt.get("canonical")
        provider = canonical.get("provider") if isinstance(canonical, dict) else None
        if (
            not isinstance(name, str) or not name
            or not isinstance(canonical, dict) or canonical.get("task_id") != task_id
            or not isinstance(provider, dict) or provider.get("name") != name
        ):
            raise ValueError(f"{task_id} invalid attempt canonical identity")
        canonicals.append(canonical)
    return canonicals
