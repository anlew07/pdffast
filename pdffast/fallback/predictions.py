"""从选中预测包装中恢复各次尝试的规范预测。"""

from __future__ import annotations

from pathlib import PurePosixPath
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


def _has_machine_code_signal(canonical: dict) -> bool:
    diagnostics = canonical.get("diagnostics") or {}
    probe = diagnostics.get("machine_code")
    if probe is None or probe == {}:
        return False
    if not isinstance(probe, dict) or probe.get("action") != "NONE":
        return True
    # Even a neutral action may carry an actual decode, probe, or numeric candidate.
    # Keep this evidence when a partial diagnostic has not assigned its action.
    return probe.get("reason") not in (None, "NO_MACHINE_CODE_SAFETY_SIGNAL") or any(
        probe.get(field) for field in (
            "kind", "provider_probe_status", "decoded_values", "long_numeric_candidates",
            "long_numeric_candidate_count", "nonempty_spatial_item_count", "provider_probe",
        )
    )


def _healthy_empty_text(canonical: dict[str, Any]) -> bool:
    text = canonical.get("text") or {}
    return (
        canonical.get("status") in ("SUCCESS", "SUCCESS_WITH_WARNINGS")
        and not canonical.get("exception")
        and not _has_machine_code_signal(canonical)
        and all(warning == "EMPTY_TEXT" for warning in canonical.get("warnings") or [])
        and text.get("availability") == "AVAILABLE"
        and isinstance(text.get("content"), str) and not text["content"].strip()
        and not any((canonical.get(key) or {}).get("items") for key in
                    ("tables", "formulas", "relations", "spatial_text"))
        and not (canonical.get("supplemental_evidence") or {}).get("blocks")
    )


def is_image_only_prediction(canonical: dict[str, Any]) -> bool:
    if not _healthy_empty_text(canonical):
        return False
    reading = canonical.get("reading_blocks") or {}
    blocks = reading.get("items")
    if reading.get("availability") != "AVAILABLE" or not isinstance(blocks, list) or not blocks:
        return False
    for block in blocks:
        if (not isinstance(block, dict) or block.get("kind") != "image"
                or not isinstance(block.get("text"), str) or block["text"].strip()
                or not isinstance(block.get("image_id"), str) or not block["image_id"].strip()):
            return False
        reference = block.get("path")
        if not isinstance(reference, str) or ":" in reference or '\\' in reference:
            return False
        path = PurePosixPath(reference)
        if (path.is_absolute() or ".." in path.parts
                or path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}):
            return False
    raw = canonical["text"].get("raw_content", "")
    if not isinstance(raw, str):
        return False
    for block in blocks:
        raw = raw.replace(f"![]({block['path']})", "")
    return not raw.strip()


def can_select_source_image(task: dict, previous: list[dict], canonical: dict) -> bool:
    """Accept an actual visual result only after all independent text attempts were empty."""
    hints = task.get("source_hints") or task.get("route_hints") or {}
    contract = task.get("output_contract") or {}
    if (hints.get("source_photo_candidate") is not True
            or task.get("task_type") != "REGION_FALLBACK"
            or task.get("capability_route") != "REGION_MULTIMODAL_PARSE"
            or not task.get("source_id") or not task.get("input_image")
            or contract.get("scope") != "region" or contract.get("structure_required")
            or contract.get("required_structure_channels_any")
            or set(contract.get("required") or []) - {"status", "text"}
            or not previous or not is_image_only_prediction(canonical)):
        return False
    for attempt in previous:
        earlier = attempt.get("canonical") or {}
        if (attempt.get("accepted") is not False
                or attempt.get("escalation_triggers") != ["EMPTY_TEXT_WHEN_REQUIRED"]
                or not _healthy_empty_text(earlier)):
            return False
        earlier_reading = (earlier.get("reading_blocks") or {}).get("items")
        earlier_raw_text = earlier["text"].get("raw_content", "")
        if (earlier_reading or earlier_raw_text) and not is_image_only_prediction(earlier):
            return False
    return True


def verified_source_image_selection(wrapper: dict, task: dict) -> bool:
    if wrapper.get("selection_kind") != "SOURCE_IMAGE":
        return False
    canonicals = resolve_attempt_canonicals(wrapper)
    attempts = wrapper["attempts"]
    if (wrapper.get("terminal_fallback_applied") is not False
            or wrapper.get("pipeline_failure") is not False or attempts[-1].get("accepted") is not True
            or attempts[-1].get("escalation_triggers") != []
            or len({a["provider"] for a in attempts}) != len(attempts)):
        return False
    return can_select_source_image(task, attempts[:-1], canonicals[-1])
