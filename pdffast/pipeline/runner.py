"""协调原生解析、质量判断、补解析和最终文档交付。"""

from __future__ import annotations

import json
import os
import traceback
from pathlib import Path
from time import monotonic
from typing import Any

from pdffast.application.execution_contract import build_execution_contract
from pdffast.application.parser_provenance import (
    build_parser_provenance,
    collect_execution_statistics,
    publish_manifest,
)
from pdffast.application.production_identity import semantic_environment_digest
from pdffast.application.production_profile import ProductionProfile
from pdffast.audit.structure_boundary import audit
from pdffast.canonical.builder import build_document
from pdffast.canonical.document_units import resolve_document_units_from_artifacts
from pdffast.errors import (
    ExecutionTimeoutError,
    NoUsableResultError,
    OutputValidationError,
    ParseCancelledError,
    ParseExecutionError,
    ProviderExecutionError,
    ProviderUnavailableError,
)
from pdffast.fallback.executor import (
    ProviderExecutionResult,
    check_execution_deadline,
    execute_provider_plan,
)
from pdffast.fallback.planner import (
    create_fallback_plan,
    discard_task_inputs,
    open_task_input_renderer,
    write_fallback_plan,
)
from pdffast.fallback.policy import (
    create_provider_execution_plan,
    write_provider_execution_plan,
)
from pdffast.fallback.router import (
    CapabilityPlan,
    create_capability_plan,
    write_capability_plan,
)
from pdffast.native.profiler import run_profiler
from pdffast.native.sections import run_section_discovery
from pdffast.native.structure import run_page_structure
from pdffast.native.tables import run_table_recovery
from pdffast.native.text_flow import (
    TextFlowResult,
    create_text_flow_result,
    write_text_flow_result,
)
from pdffast.pipeline.context import PipelineContext
from pdffast.quality.evidence import create_evidence_report, write_evidence_report
from pdffast.quality.gate import (
    QualityReport,
    evaluate_evidence_report,
    write_quality_report,
)
from pdffast.render.llm_ready import build_rendered_document
from pdffast.result import ParseResult
from pdffast.runtime import capture_runtime_output, observe_parse, runtime_progress


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _check_locked_environment(snapshot: ProductionProfile) -> None:
    # cv2 导入时只为后续子进程修改 LD_LIBRARY_PATH。
    # 锁定的 Worker 使用预检时记录的原始环境。
    current = {key: value for key, value in os.environ.items() if key != "LD_LIBRARY_PATH"}
    expected = {key: value for key, value in snapshot.environment.items() if key != "LD_LIBRARY_PATH"}
    if semantic_environment_digest(current) != semantic_environment_digest(expected):
        raise ValueError("locked parse semantic environment changed after preflight")


def assemble_document(
    context: PipelineContext, *, selection: ProviderExecutionResult | None = None,
    section_alignment: dict[str, Any] | None = None,
    text_flow: TextFlowResult | None = None,
    quality_report: QualityReport | None = None,
    capability_plan: CapabilityPlan | None = None,
    written_sha256: dict[Path, str] | None = None,
    deadline: float | None = None,
) -> dict[str, Any]:
    """组装结构化文档，渲染 Markdown，并审计最终结果。"""

    a = context.artifacts
    native = a.native
    observable = a.observability
    providers = a.providers
    result_paths = a.result
    diagnostics = a.diagnostics
    coverage = ()
    admissions = ()
    if section_alignment is not None or native.sections.is_file():
        coverage, admissions = resolve_document_units_from_artifacts(
            native.sections,
            native.text_flow,
            providers.selected_index,
            providers.selected_dir,
            selected_index=selection.selected_index if selection is not None else None,
            selected_predictions=selection.selected_predictions if selection is not None else None,
            native_structure=section_alignment,
            native_flow=text_flow.normalized_flow if text_flow is not None else None,
        )
    runtime_progress("canonical_started", "canonical")
    canonical = build_document(
        native.text_flow,
        observable.quality,
        observable.capability_plan,
        providers.selected_index,
        providers.selected_dir,
        document_units=coverage,
        admissions=admissions,
        selected_index_data=selection.selected_index if selection is not None else None,
        selected_predictions=selection.selected_predictions if selection is not None else None,
        native_flow_data=text_flow.normalized_flow if text_flow is not None else None,
        quality_data=quality_report.data if quality_report is not None else None,
        plan_data=capability_plan.data if capability_plan is not None else None,
        written_sha256=written_sha256,
        compact_fallback_content=context.output_mode == "minimal",
    )
    keep_snapshots = context.output_mode != "minimal"
    if keep_snapshots:
        canonical_json = json.dumps(canonical, ensure_ascii=False, indent=2)
    else:
        canonical_json = json.dumps(canonical, ensure_ascii=False, separators=(",", ":"))
    canonical_path = result_paths.document_json
    if keep_snapshots:
        canonical_path = result_paths.canonical_snapshot
        canonical_path.parent.mkdir(parents=True, exist_ok=True)
        canonical_path.write_text(canonical_json, encoding="utf-8")
    runtime_progress("canonical_completed", "canonical")

    runtime_progress("renderer_started", "renderer")
    markdown, manifest = build_rendered_document(canonical)
    markdown_path = result_paths.document_md
    if keep_snapshots:
        markdown_path = result_paths.rendered_snapshot
        markdown_path.parent.mkdir(parents=True, exist_ok=True)
        markdown_path.write_text(markdown, encoding="utf-8")
    manifest["inputs"] = {"canonical_document": str(canonical_path)}
    manifest["outputs"] = {
        "llm_ready_markdown": str(markdown_path),
        "render_manifest": str(observable.render_manifest),
    }
    observable.render_manifest.parent.mkdir(parents=True, exist_ok=True)
    observable.render_manifest.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    runtime_progress("renderer_completed", "renderer")

    runtime_progress("audit_started", "audit")
    result = audit(
        text_flow.normalized_flow if text_flow is not None else _load(native.text_flow),
        quality_report.data if quality_report is not None else _load(observable.quality),
        canonical,
        manifest,
        markdown=markdown,
    )
    audit_passed = result.get("validation", {}).get("pass") is True
    if not audit_passed and context.input_metadata:
        result["input"] = context.input_metadata
    audit_json = json.dumps(result, ensure_ascii=False, indent=2)
    if keep_snapshots:
        observable.structure_audit.parent.mkdir(parents=True, exist_ok=True)
        observable.structure_audit.write_text(audit_json, encoding="utf-8")
    runtime_progress("audit_completed", "audit")
    check_execution_deadline(deadline)
    runtime_progress("result_writing_started", "result_writing")
    result_paths.dir.mkdir(parents=True, exist_ok=True)
    result_paths.document_json.write_text(canonical_json, encoding="utf-8")
    result_paths.document_md.write_text(markdown, encoding="utf-8")
    result_paths.audit_json.write_text(audit_json, encoding="utf-8")
    if not audit_passed:
        raise OutputValidationError(
            "PDF parse failed structure audit", run_dir=context.run_dir,
            log_path=diagnostics.pipeline_log,
        )
    public_manifest: dict[str, Any] = {
        "run_id": context.run_id,
        "case_id": context.case_id,
        "output_mode": context.output_mode,
        "result": {
            "document": str(result_paths.document_json),
            "markdown": str(result_paths.document_md),
            "audit": str(result_paths.audit_json),
        },
    }
    if context.input_metadata:
        public_manifest["input"] = context.input_metadata
    if context.output_mode in {"diagnostic", "full"}:
        public_manifest["diagnostics"] = {"log": str(diagnostics.pipeline_log)}
    if not context.defer_result_manifest:
        check_execution_deadline(deadline)
        publish_manifest(
            result_paths.manifest_json, public_manifest,
            before_publish=lambda: check_execution_deadline(deadline),
        )
    return {
        "public_manifest": public_manifest,
        "canonical": canonical,
        "markdown": markdown,
        "render_manifest": manifest,
        "structure_audit": result,
        "result_dir": result_paths.dir,
        "result_document": result_paths.document_json,
        "result_markdown": result_paths.document_md,
        "result_audit": result_paths.audit_json,
        "result_manifest": result_paths.manifest_json,
        "pipeline_log": diagnostics.pipeline_log,
        "output_mode": context.output_mode,
    }


# 保留既有回放工具使用的入口名。
run_stage10 = assemble_document


def run_core_pipeline(
    context: PipelineContext,
    *,
    provider_configs: dict[str, dict[str, Any]] | None = None,
    registry: Any | None = None,
    normalizer: Any | None = None,
    provider_chain_overrides: dict[str, list[str]] | None = None,
    execute_providers: bool = False,
    locked_profile: ProductionProfile | None = None,
    production_identity: dict[str, Any] | None = None,
) -> ParseResult:
    """执行完整解析并返回业务结果。关闭工具执行时，生成补解析计划后即报错。"""

    deadline = context.execution_deadline
    if deadline is None and context.max_wall_seconds is not None:
        deadline = monotonic() + context.max_wall_seconds

    def progress(event: str, phase: str) -> None:
        check_execution_deadline(deadline)
        runtime_progress(event, phase)

    a = context.artifacts
    native = a.native
    observable = a.observability
    providers = a.providers
    diagnostics = a.diagnostics
    observation = None
    publication_started = False
    keep_diagnostics = context.output_mode != "minimal"
    try:
        check_execution_deadline(deadline)
        if locked_profile is not None and (
            production_identity is None or production_identity["status"] != "PASS"
            or provider_configs is not locked_profile.configs or registry is not locked_profile.registry
            or provider_chain_overrides is not locked_profile.chains or not context.defer_result_manifest
        ):
            raise ValueError("locked execution requires its verified configuration snapshot")
        if locked_profile is not None:
            _check_locked_environment(locked_profile)
        check_execution_deadline(deadline)
        with observe_parse(
            context.run_id,
            log_path=diagnostics.pipeline_log if context.capture_output else None,
        ) as observation, capture_runtime_output(diagnostics.pipeline_log, enabled=context.capture_output):
            progress("native_analysis_started", "native_observation")
            snapshot_pages: dict[int, dict[str, Any]] = {}
            snapshot_meta: dict[str, Any] = {}
            profile = run_profiler(
                pdf_path=context.pdf,
                profile_output=native.profile,
                snapshot_output=native.snapshot,
                write_snapshot=keep_diagnostics,
                table_mode=context.table_mode,
                snapshot_pages=snapshot_pages,
                snapshot_meta=snapshot_meta,
                check_budget=lambda: check_execution_deadline(deadline),
            )
            progress("native_observation_completed", "section_discovery")
            section_alignment = run_section_discovery(
                profile_path=native.profile,
                snapshot_path=native.snapshot,
                output_path=native.sections,
                profile=profile,
                snapshot_pages=snapshot_pages,
            )
            progress("section_discovery_completed", "page_structure")
            page_structure = run_page_structure(
                snapshot_path=native.snapshot,
                profile_path=native.profile,
                alignment_path=native.sections,
                output_path=native.page_structure,
                snapshot_meta=snapshot_meta,
                snapshot_pages=snapshot_pages,
                section_alignment=section_alignment,
                profile=profile,
            )
            progress("page_structure_completed", "table_recovery")
            table_result = run_table_recovery(
                structure_path=native.page_structure,
                snapshot_path=native.snapshot,
                output_dir=native.tables.parent,
                page_structure=page_structure,
                snapshot_pages=snapshot_pages,
                include_markdown=keep_diagnostics,
            )
            progress("table_recovery_completed", "text_flow")
            text_flow_result = create_text_flow_result(
                snapshot_path=native.snapshot,
                structure_path=native.page_structure,
                table_result_path=native.tables,
                table_result=table_result,
                snapshot_meta=snapshot_meta,
                snapshot_pages=snapshot_pages,
                page_structure=page_structure,
            )
            flow_digest = write_text_flow_result(
                text_flow_result, diagnostics.text_flow_dir,
                include_markdown=keep_diagnostics, include_cross_page_details=keep_diagnostics,
                compact_diagnostics=not keep_diagnostics,
            )
            progress("native_analysis_finished", "native_analysis")
            progress("evidence_started", "evidence")
            evidence_report = create_evidence_report(
                profile_path=native.profile,
                snapshot_path=native.snapshot,
                alignment_path=native.sections,
                structure_path=native.page_structure,
                stage5_path=native.tables,
                stage6_dir=diagnostics.text_flow_dir,
                text_flow=text_flow_result,
                table_result=table_result,
                profile=profile,
                snapshot_meta=snapshot_meta,
                snapshot_pages=snapshot_pages,
                section_alignment=section_alignment,
                page_structure=page_structure,
            )
            del snapshot_meta, snapshot_pages, page_structure, profile, table_result
            # Stage 10 只读取归一化结果，避免在 OCR 期间持有原生诊断树。
            text_flow_result = TextFlowResult(
                noise={}, reading_order={}, paragraphs={}, cross_page_paragraphs={},
                normalized_flow=text_flow_result.normalized_flow,
            )
            write_evidence_report(
                evidence_report, observable.evidence.parent, include_markdown=keep_diagnostics,
                compact=not keep_diagnostics,
            )
            check_execution_deadline(deadline)
            progress("evidence_completed", "quality")
            quality_report = evaluate_evidence_report(
                evidence_report,
                manifest_path=observable.evidence,
                pdf_path=context.pdf,
                output_dir=observable.quality.parent,
                probe_dpi=context.region_dpi,
                save_probe_crops=keep_diagnostics,
            )
            del evidence_report
            quality_digest = write_quality_report(
                quality_report, observable.quality.parent, include_markdown=keep_diagnostics,
            )
            check_execution_deadline(deadline)
            progress("quality_completed", "quality")
            progress("fallback_planning_started", "fallback_planning")
            fallback_plan = create_fallback_plan(
                quality_report=quality_report,
                quality_gate_path=observable.quality,
                pdf_path=context.pdf,
                output_dir=observable.fallback_plan.parent,
                page_dpi=context.page_dpi,
                region_dpi=context.region_dpi,
                render_inputs=True,
                temporary_inputs=not keep_diagnostics,
                defer_inputs=True,
            )
            write_fallback_plan(
                fallback_plan, observable.fallback_plan.parent, include_markdown=keep_diagnostics,
            )
            progress("fallback_planning_completed", "fallback_planning")
            progress("capability_routing_started", "capability_routing")
            capability_plan = create_capability_plan(fallback_plan=fallback_plan, manifest_path=observable.fallback_plan)
            plan_digest = write_capability_plan(
                capability_plan, observable.capability_plan.parent, include_markdown=keep_diagnostics,
            )
            progress("capability_routing_completed", "provider_policy")
            execution_plan = create_provider_execution_plan(
                capability_plan, context.route_candidates,
                provider_chain_overrides=provider_chain_overrides,
                route_candidates=locked_profile.candidates if locked_profile else None,
            )
            write_provider_execution_plan(
                execution_plan, observable.execution_plan.parent, include_markdown=keep_diagnostics,
            )

            if not execute_providers:
                raise RuntimeError("补解析工具执行已关闭，请设置 execute_providers=True 并提供运行依赖")
            if provider_configs is None or registry is None or normalizer is None:
                raise ValueError("provider_configs, registry, and normalizer are required when execute_providers=True")
            progress("provider_execution_started", "provider_execution")
            try:
                with open_task_input_renderer(
                    fallback_plan, context.pdf, page_dpi=context.page_dpi, region_dpi=context.region_dpi,
                ) as materialize_input:
                    production = execute_provider_plan(
                        execution_plan=execution_plan, provider_configs=provider_configs, registry=registry,
                        normalizer=normalizer, output_dir=providers.execution_dir,
                        locked_routes=locked_profile.chains if locked_profile else None,
                        compact_selected_predictions=not keep_diagnostics,
                        deadline=deadline,
                        materialize_input=materialize_input,
                    )
            except BaseException as exc:
                if fallback_plan.data["summary"]["rendered_input_count"]:
                    try:
                        write_fallback_plan(
                            fallback_plan, observable.fallback_plan.parent, include_markdown=keep_diagnostics,
                        )
                    except OSError as write_error:
                        exc.add_note(f"无法记录已生成的补解析输入：{write_error}")
                raise
            if fallback_plan.data["summary"]["rendered_input_count"]:
                write_fallback_plan(
                    fallback_plan, observable.fallback_plan.parent, include_markdown=keep_diagnostics,
                )
            check_execution_deadline(deadline)
            statistics = None
            if locked_profile is not None:
                statistics = collect_execution_statistics(
                    execution_plan, production, locked_profile.allowed,
                    output_dir=providers.execution_dir,
                    plan_path=observable.execution_plan.parent / "runtime_escalation_policy.json",
                )
                if statistics["pipeline_failure_count"]:
                    # 最终文档要求每个任务都有选中结果或明确的终止处理。
                    raise ProviderExecutionError(
                        "Required Provider tasks exhausted their execution chains",
                        run_dir=context.run_dir,
                        log_path=diagnostics.pipeline_log,
                        details={
                            "pipeline_failure_count": statistics["pipeline_failure_count"],
                            "attempted_provider_counts": statistics["attempted_provider_counts"],
                            "task_ids": [item["task_id"] for item in production.selected_predictions
                                         if item["pipeline_failure"]],
                        },
                    )
            check_execution_deadline(deadline)
            written_sha256 = {
                native.text_flow: flow_digest,
                observable.quality: quality_digest,
                observable.capability_plan: plan_digest,
            }
            if production.selected_index_sha256 is not None:
                written_sha256[providers.selected_index] = production.selected_index_sha256
            final = assemble_document(
                context, selection=production, section_alignment=section_alignment,
                text_flow=text_flow_result, quality_report=quality_report,
                capability_plan=capability_plan, written_sha256=written_sha256, deadline=deadline,
            )
            final["production_manifest"] = production.manifest
            render_manifest = final["render_manifest"]
            if statistics is not None:
                versioned = context.execution_request is not None
                if versioned and render_manifest["validation"]["pass"] is not True:
                    raise OutputValidationError(
                        "Locked parse failed renderer validation", run_dir=context.run_dir,
                        log_path=diagnostics.pipeline_log,
                    )
                requires_content = versioned or statistics["terminal_preserve_count"] > 0
                if not final["markdown"].strip() or (
                    requires_content and render_manifest["summary"]["has_usable_content"] is not True
                ):
                    raise NoUsableResultError(
                        "No usable Markdown was rendered", run_dir=context.run_dir,
                        log_path=diagnostics.pipeline_log,
                    )
                provenance = build_parser_provenance(production_identity, statistics)
                final["parser_provenance"] = provenance
                final["public_manifest"]["parser_provenance"] = provenance
                progress("execution_contract_started", "execution_contract")
                execution_contract = build_execution_contract(
                    context,
                    production_identity=production_identity,
                    statistics=statistics,
                    execution_plan=execution_plan,
                    production_manifest=production.manifest,
                )
                final["execution_contract"] = execution_contract
                final["public_manifest"]["execution_contract"] = execution_contract
            result = ParseResult.from_pipeline(context, final)
        if locked_profile is not None:
            publication_started = True
            check_execution_deadline(deadline)
            _check_locked_environment(locked_profile)
            check_execution_deadline(deadline)
            publish_manifest(
                a.result.manifest_json, final["public_manifest"],
                before_publish=lambda: check_execution_deadline(deadline),
            )
        if (
            not keep_diagnostics
            and result.audit.get("validation", {}).get("pass") is True
            and render_manifest.get("validation", {}).get("pass") is True
            and render_manifest.get("summary", {}).get("has_usable_content") is True
        ):
            summary = production.manifest.get("summary")
            if summary and not (summary.get("pipeline_failure_count") or summary.get("terminal_preserve_count")):
                discard_task_inputs(fallback_plan)
        return result
    except ParseCancelledError as exc:
        exc.run_id = context.run_id
        exc.run_dir = context.run_dir
        exc.log_path = diagnostics.pipeline_log
        raise
    except (ProviderExecutionError, ExecutionTimeoutError) as exc:
        if exc.run_dir is None:
            exc.run_dir = context.run_dir
        if exc.log_path is None:
            exc.log_path = diagnostics.pipeline_log
        raise
    except ParseExecutionError:
        raise
    except Exception as exc:
        if context.capture_output:
            try:
                diagnostics.pipeline_log.parent.mkdir(parents=True, exist_ok=True)
                with diagnostics.pipeline_log.open("a", encoding="utf-8") as stream:
                    traceback.print_exc(file=stream)
            except OSError:
                pass
        stage, details = observation.failure_context() if observation is not None else ("parse_preparation", {})
        if publication_started:
            stage = "manifest_publication"
        details["cause_type"] = type(exc).__name__
        error_type = {
            "provider_initialization": ProviderUnavailableError,
            "provider_execution": ProviderExecutionError,
        }.get(stage, ParseExecutionError)
        raise error_type(
            f"PDF 解析失败：{type(exc).__name__}: {exc}",
            run_dir=context.run_dir,
            log_path=diagnostics.pipeline_log,
            stage=stage,
            details=details,
        ) from exc
