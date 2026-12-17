from __future__ import annotations

import json
import logging
from collections import Counter, defaultdict
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Any, Callable, Iterator

from pdffast._json_artifact import write_json_artifact
from pdffast.errors import ExecutionTimeoutError
from pdffast.fallback.policy import ProviderExecutionPlan
from pdffast.fallback.predictions import can_select_source_image
from pdffast.pipeline.artifacts import ProviderArtifactPaths
from pdffast.providers.base import (
    Provider, ProviderAssetIntegrityError, ProviderTask, RawProviderResult,
)
from pdffast.providers.normalizers.supplemental import supplemental_diagnostics
from pdffast.providers.runtime.registry import (
    ProviderClosureError,
    validate_runtime_provider_closure,
)
from pdffast.providers.runtime.workers import WorkerShutdownError
from pdffast.runtime import check_execution_budget, current_observation

SUCCESS_STATUSES = {"SUCCESS", "SUCCESS_WITH_WARNINGS"}
_NON_RECOVERABLE_ERRORS = (
    ProviderClosureError, ProviderAssetIntegrityError, WorkerShutdownError, ExecutionTimeoutError,
)


@dataclass(frozen=True)
class ProviderExecutionResult:
    manifest: dict[str, Any]
    selected_index: dict[str, Any]
    selected_predictions: list[dict[str, Any]]
    selected_index_sha256: str | None = None


def _provider_chain(task: dict[str, Any]) -> list[str]:
    chain = [
        str(item.get("provider") or "").strip()
        for item in task.get("provider_chain") or []
        if isinstance(item, dict)
    ]
    if not chain or any(not item for item in chain):
        raise ValueError(f"task={task.get('task_id')} provider_chain 为空或非法")
    return chain


def _channel_has_items(canonical: dict[str, Any], channel: str) -> bool:
    value = canonical.get(channel)
    return bool(
        isinstance(value, dict)
        and value.get("availability") == "AVAILABLE"
        and isinstance(value.get("items"), list)
        and value["items"]
    )


def _failed_prediction(task_id: str, provider: str, error: str) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "provider": {"name": provider},
        "status": "FAILED",
        "text": {"availability": "NOT_EMITTED", "content": ""},
        "tables": {"availability": "NOT_EMITTED", "items": []},
        "formulas": {"availability": "NOT_EMITTED", "items": []},
        "reading_blocks": {"availability": "NOT_EMITTED", "items": []},
        "relations": {"availability": "NOT_EMITTED", "items": []},
        "exception": error,
    }


def _evaluate(canonical: dict[str, Any], task: dict[str, Any]) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    if str(canonical.get("status") or "") not in SUCCESS_STATUSES:
        reasons.append("PROVIDER_EXECUTION_ERROR")

    text = canonical.get("text") if isinstance(canonical.get("text"), dict) else {}
    contract = task.get("output_contract") or {}
    required = {str(item) for item in contract.get("required") or []}
    if "text" in required and text.get("availability") != "AVAILABLE":
        reasons.append("TEXT_CHANNEL_UNAVAILABLE")
    if contract.get("empty_text_requires_warning") and not str(
        text.get("content") or ""
    ).strip():
        reasons.append("EMPTY_TEXT_WHEN_REQUIRED")

    structure_channels = [
        str(item)
        for item in contract.get("required_structure_channels_any") or []
        if str(item)
    ]
    if structure_channels and not any(
        _channel_has_items(canonical, channel) for channel in structure_channels
    ):
        reasons.append("REQUIRED_STRUCTURE_CHANNEL_UNAVAILABLE")
    reasons = list(dict.fromkeys(reasons))
    return not reasons, reasons


def _write_json(path: Path, value: Any, *, compact: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            value, ensure_ascii=False,
            indent=None if compact else 2,
            separators=(",", ":") if compact else None,
        ) + "\n",
        encoding="utf-8",
    )


def check_execution_deadline(deadline: float | None) -> None:
    """在进入下一次操作前检查取消信号和本轮剩余时间。"""
    check_execution_budget(deadline, clock=monotonic)


@contextmanager
def _provider_operation(deadline: float | None) -> Iterator[None]:
    check_execution_deadline(deadline)
    try:
        yield
    except _NON_RECOVERABLE_ERRORS:
        raise
    except Exception:
        check_execution_deadline(deadline)
        raise
    check_execution_deadline(deadline)


def execute_provider_plan(
    *,
    execution_plan: ProviderExecutionPlan,
    provider_configs: dict[str, dict[str, Any]],
    registry: Any,
    normalizer: Callable[..., dict[str, Any]],
    output_dir: Path,
    locked_routes: dict[str, list[str]] | None = None,
    compact_selected_predictions: bool = False,
    deadline: float | None = None,
    materialize_input: Callable[[str], None] | None = None,
) -> ProviderExecutionResult:
    """按确定的升级轮次执行服务商链，并按配置保存预测证据。"""
    policy = deepcopy(execution_plan.data) if locked_routes is not None else execution_plan.data
    tasks = policy.get("tasks")
    if not isinstance(tasks, list):
        raise ValueError("execution plan must contain tasks")
    policy_ids = [str(task.get("task_id") or "") for task in tasks]
    if not all(policy_ids) or len(set(policy_ids)) != len(policy_ids):
        raise ValueError("execution plan task_id is empty or duplicated")
    if any(Path(key).name != key or key in {".", ".."} for key in policy_ids):
        raise ValueError("execution plan task_id must be a single filename component")

    observation = current_observation()
    if observation is not None:
        observation.tasks_known(len(policy_ids))
    with _provider_operation(deadline):
        validate_runtime_provider_closure(
            policy, provider_configs, registry=registry, locked_routes=locked_routes,
        )

    paths = ProviderArtifactPaths.for_execution(Path(output_dir))
    task_index = {str(task["task_id"]): task for task in tasks}
    chains = {key: _provider_chain(task) for key, task in task_index.items()}
    # 统计所有未消耗的候选位置，包括其他任务可能在后续轮次才需要的引擎。
    remaining = Counter(name for chain in chains.values() for name in chain)
    states = {
        task_id: {
            "next_index": 0,
            "attempts": [],
            "selected_provider": None,
            "selected_canonical": None,
            "terminal": False,
            "failure": False,
            "done": False,
        }
        for task_id in policy_ids
    }
    providers: dict[str, Provider] = {}
    startup_errors: dict[str, str] = {}
    prepared_inputs: set[str] = set()
    batch_history: list[dict[str, Any]] = []

    cleanup_errors: list[tuple[str, BaseException]] = []

    def close_providers(names: list[str], *, final: bool = False) -> None:
        for name in names:
            provider = providers.pop(name)
            try:
                provider.close()
            except BaseException as exc:
                # 明确取消或进程中断立即停止派发。最终清理仍要尝试关闭所有已启动的引擎。
                if not final and not isinstance(exc, Exception):
                    raise
                cleanup_errors.append((name, exc))
                if observation is not None:
                    observation.failure("provider_cleanup_failed", exc, provider=name)
                else:
                    logging.getLogger(__name__).error("Provider cleanup failed: %s", name, exc_info=True)

    def check_cleanup() -> None:
        if cleanup_errors:
            failed_provider, cleanup_error = cleanup_errors[0]
            if observation is not None:
                observation.mark_provider_cleanup_failure(failed_provider)
            raise cleanup_error

    execution_error: BaseException | None = None
    try:
        wave = 0
        completed = 0
        while completed < len(policy_ids):
            groups: dict[str, list[str]] = defaultdict(list)
            for task_id in policy_ids:
                state = states[task_id]
                if state["done"]:
                    continue
                task = task_index[task_id]
                chain = chains[task_id]
                if state["next_index"] >= len(chain):
                    terminal = task.get("terminal_fallback")
                    if isinstance(terminal, dict) and terminal.get("action"):
                        state["terminal"] = True
                    else:
                        state["failure"] = True
                    state["done"] = True
                    completed += 1
                    if observation is not None:
                        observation.tasks_completed(completed)
                    continue
                groups[chain[state["next_index"]]].append(task_id)

            for provider_name in sorted(groups):
                check_execution_deadline(deadline)
                provider = providers.get(provider_name)
                if provider is None and provider_name not in startup_errors:
                    if observation is not None:
                        observation.provider_started(provider_name, groups[provider_name])
                    try:
                        config = provider_configs[provider_name]
                        with _provider_operation(deadline):
                            provider = registry.create(provider_name, config)
                            providers[provider_name] = provider
                            if deadline is not None:
                                set_deadline = getattr(provider, "set_deadline", None)
                                if callable(set_deadline):
                                    set_deadline(deadline)
                        with _provider_operation(deadline):
                            probe = getattr(provider, "preflight_for_execution", provider.preflight)
                            preflight = probe()
                        if not preflight.available:
                            raise RuntimeError(
                                f"provider preflight failed: {provider_name}: {preflight.detail}"
                            )
                        with _provider_operation(deadline):
                            provider.initialize()
                    except _NON_RECOVERABLE_ERRORS:
                        raise
                    except Exception as exc:
                        if locked_routes is not None:
                            raise
                        if observation is not None:
                            observation.failure("provider_startup_failed", exc)
                        # 先回收启动了一部分的引擎，再把任务交给后续候选。
                        failed_provider = providers.pop(provider_name, None)
                        if failed_provider is not None:
                            try:
                                failed_provider.close()
                            except Exception as cleanup_error:
                                if observation is not None:
                                    observation.failure("provider_cleanup_failed", cleanup_error, provider=provider_name)
                                exc.add_note(f"Provider {provider_name} 清理失败：{type(cleanup_error).__name__}")
                                raise exc from cleanup_error
                        startup_errors[provider_name] = f"{type(exc).__name__}: {exc}"
                    else:
                        if observation is not None:
                            observation.progress("provider_initialized", "provider_execution")

                task_ids = groups[provider_name]
                batch_history.append(
                    {"wave": wave, "provider": provider_name, "task_ids": task_ids}
                )
                for task_id in task_ids:
                    check_execution_deadline(deadline)
                    task = task_index[task_id]
                    chain = chains[task_id]
                    state = states[task_id]
                    startup_error = startup_errors.get(provider_name)
                    if startup_error is None and materialize_input is not None and task_id not in prepared_inputs:
                        # 输入错误属于任务本身，换识别工具也无法恢复。
                        if observation is not None:
                            observation.progress("fallback_input_rendering", "fallback_planning")
                        with _provider_operation(deadline):
                            materialize_input(task_id)
                        prepared_inputs.add(task_id)
                    if observation is not None:
                        observation.task_started(provider_name, task_id)
                    raw = None
                    if startup_error is not None:
                        canonical = _failed_prediction(task_id, provider_name, startup_error)
                    else:
                        try:
                            # 同一任务的不同候选也需独立回放。引擎可能复用固定文件名或清空输出子目录。
                            attempt_dir = paths.attempt_dir(task_id, state["next_index"])
                            metadata = deepcopy(task) if locked_routes is not None else task.copy()
                            metadata["raw_output_dir"] = str(attempt_dir)
                            with _provider_operation(deadline):
                                raw = provider.execute(
                                    ProviderTask(
                                        task_id=task_id,
                                        capability_route=str(task.get("capability_route") or ""),
                                        input_image=Path(str(task.get("input_image") or "")),
                                        metadata=metadata,
                                        deadline=deadline,
                                    )
                                )
                            if locked_routes is not None and (raw.provider != provider_name or raw.task_id != task_id):
                                raise ProviderClosureError(f"task={task_id}: Provider result identity mismatch")
                            with _provider_operation(deadline):
                                canonical = normalizer(
                                    raw,
                                    task,
                                    result_path=attempt_dir / "task_result.json",
                                    manifest_path=attempt_dir / "runtime_manifest.json",
                                )
                            if locked_routes is not None and (
                                canonical.get("task_id") != task_id
                                or (canonical.get("provider") or {}).get("name") != provider_name
                            ):
                                raise ProviderClosureError(f"task={task_id}: normalized Provider identity mismatch")
                        except _NON_RECOVERABLE_ERRORS:
                            raise
                        except Exception as exc:
                            if observation is not None:
                                observation.failure("provider_task_failed", exc)
                            canonical = _failed_prediction(task_id, provider_name, f"{type(exc).__name__}: {exc}")
                    diagnostic_task = dict(task, provider=provider_name)
                    diagnostic = supplemental_diagnostics(
                        raw, diagnostic_task,
                        run_id=observation.run_id if observation is not None else None,
                    )
                    if canonical.get("exception") is not None:
                        diagnostic["attempt_error"] = canonical["exception"]
                    if observation is not None and (
                        diagnostic["observed_retained_count"] or
                        (provider_name == "mineru_local" and diagnostic["capture_status"] != "COMPLETE")
                    ):
                        observation.diagnostic("supplemental_evidence_observed", supplemental_diagnostics=diagnostic)
                    accepted, triggers = (
                        (False, ["PROVIDER_STARTUP_FAILED"]) if startup_error is not None
                        else _evaluate(canonical, task)
                    )
                    if (
                        triggers == ["EMPTY_TEXT_WHEN_REQUIRED"]
                        and state["next_index"] + 1 == len(chain)
                        and can_select_source_image(task, state["attempts"], canonical)
                    ):
                        accepted, triggers = True, []
                        state["selection_kind"] = "SOURCE_IMAGE"
                    attempt = {
                        "provider": provider_name,
                        "chain_index": state["next_index"],
                        "accepted": accepted,
                        "escalation_triggers": triggers,
                        "canonical": canonical,
                        "supplemental_diagnostics": diagnostic,
                    }
                    if compact_selected_predictions and accepted:
                        # 已接受的预测由包装对象中的 selected_canonical 保存。
                        del attempt["canonical"]
                    state["attempts"].append(attempt)
                    remaining[provider_name] -= 1
                    if accepted:
                        # 结果已采用，未尝试的后续候选也不再需要。
                        remaining.subtract(chain[state["next_index"] + 1:])
                        state["selected_provider"] = provider_name
                        state["selected_canonical"] = canonical
                        state["done"] = True
                        completed += 1
                    else:
                        state["next_index"] += 1
                    if observation is not None:
                        observation.task_finished(
                            accepted=accepted, completed=completed,
                            status=str(canonical.get("status") or ""),
                        )
                # 本组的结果也可能排除其他候选。启动下一组前释放已无任务可达的引擎。
                close_providers([name for name in providers if remaining[name] == 0])
            # 清理失败仍在轮末上报，不能跳过同轮其他组，也不能进入下一轮。
            check_cleanup()
            wave += 1
    except BaseException as exc:
        execution_error = exc
        if observation is not None:
            observation.failure("provider_execution_failed", exc)
        raise
    finally:
        close_providers(list(providers), final=True)
        if execution_error is None:
            check_cleanup()

    # 只有在时限内走完整条链，才能按策略记录终止保全。
    check_execution_deadline(deadline)
    selected_counts: Counter[str] = Counter()
    attempt_counts: Counter[str] = Counter()
    selected_index: list[dict[str, Any]] = []
    selected_predictions: list[dict[str, Any]] = []
    accepted_count = terminal_count = failure_count = escalated_count = 0
    for task_id in policy_ids:
        task = task_index[task_id]
        state = states[task_id]
        selected_provider = state["selected_provider"]
        if selected_provider:
            accepted_count += 1
            selected_counts[selected_provider] += 1
        terminal_count += int(state["terminal"])
        failure_count += int(state["failure"])
        escalated_count += int(len(state["attempts"]) > 1)
        for attempt in state["attempts"]:
            attempt_counts[attempt["provider"]] += 1

        wrapper = {
            "task_id": task_id,
            "task_type": task.get("task_type"),
            "page_number": task.get("page_number"),
            "source_id": task.get("source_id"),
            "capability_route": task.get("capability_route"),
            "ground_truth_used": False,
            "selected_provider": selected_provider,
            "terminal_fallback_applied": bool(state["terminal"]),
            "terminal_fallback_action": (
                (task.get("terminal_fallback") or {}).get("action")
                if state["terminal"] else None
            ),
            "pipeline_failure": bool(state["failure"]),
            "attempts": state["attempts"],
            "selected_canonical": state["selected_canonical"],
        }
        if "selection_kind" in state:
            wrapper["selection_kind"] = state["selection_kind"]
        if not compact_selected_predictions:
            # 完整模式继续提供旧调用方使用的字段别名。
            wrapper["canonical_prediction"] = state["selected_canonical"]
        selected_path = paths.selected_prediction(task_id)
        _write_json(selected_path, wrapper, compact=compact_selected_predictions)
        selected_predictions.append(wrapper)
        selected_index.append(
            {
                "task_id": task_id,
                "selected_provider": selected_provider,
                "terminal_fallback_applied": bool(state["terminal"]),
                "pipeline_failure": bool(state["failure"]),
                "selected_prediction": str(selected_path),
            }
        )

    summary = {
        "task_count": len(policy_ids),
        "accepted_task_count": accepted_count,
        "terminal_preserve_count": terminal_count,
        "pipeline_failure_count": failure_count,
        "escalated_count": escalated_count,
        "escalated_rate": round(escalated_count / len(policy_ids), 8) if policy_ids else 0.0,
        "selected_provider_counts": dict(sorted(selected_counts.items())),
        "attempt_provider_counts": dict(sorted(attempt_counts.items())),
        "selected_artifact_count": len(selected_index),
    }
    manifest = {
        "schema_version": "1.0",
        "stage": 9,
        "substage": "9.8",
        "name": "full_production_fallback_executor",
        "status": "COMPLETED_WITH_PIPELINE_FAILURES" if failure_count else "COMPLETED",
        "source_file": policy.get("source_file"),
        "summary": summary,
        "batch_history": batch_history,
        "supplemental_diagnostics": [
            dict(attempt["supplemental_diagnostics"], accepted=attempt["accepted"])
            for state in states.values() for attempt in state["attempts"]
        ],
        "selected_predictions": selected_index,
    }
    check_execution_deadline(deadline)
    _write_json(paths.production_manifest, manifest)
    index = {
        "schema_version": "1.0",
        "stage": 9,
        "substage": "9.8",
        "name": "selected_prediction_index",
        "source_file": policy.get("source_file"),
        "page_count": policy.get("page_count"),
        "task_count": len(selected_index),
        "items": selected_index,
    }
    index_digest = write_json_artifact(paths.selected_index, index, newline=True)
    if observation is not None:
        observation.providers_finished()
    return ProviderExecutionResult(manifest, index, selected_predictions, index_digest)


def execute_fallback(
    *,
    policy: dict[str, Any],
    plan: dict[str, Any],
    provider_configs: dict[str, dict[str, Any]],
    registry: Any,
    normalizer: Callable[..., dict[str, Any]],
    output_dir: Path,
) -> dict[str, Any]:
    """兼容接口，用于验证路由策略是否与服务商计划一致。"""
    tasks = policy.get("tasks")
    plan_tasks = plan.get("tasks")
    if not isinstance(tasks, list) or not isinstance(plan_tasks, list):
        raise ValueError("policy and plan must contain tasks")
    policy_ids = [str(task.get("task_id") or "") for task in tasks]
    plan_ids = [str(task.get("task_id") or "") for task in plan_tasks]
    if not all(policy_ids) or set(policy_ids) != set(plan_ids):
        raise ValueError("policy/plan task_id 集不一致")
    return execute_provider_plan(
        execution_plan=ProviderExecutionPlan(policy),
        provider_configs=provider_configs,
        registry=registry,
        normalizer=normalizer,
        output_dir=output_dir,
    ).manifest
