"""处理单次 PDFFast 解析请求的应用服务。"""

from __future__ import annotations

import fcntl
import json
import os
from contextlib import contextmanager
from collections.abc import Mapping
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from time import monotonic
from typing import Any

from pdffast.application.execution_contract import validate_execution_request
from pdffast.application.input_fingerprint import fingerprint_input as _fingerprint
from pdffast.application.production_preflight import preflight_snapshot
from pdffast.application.production_profile import (
    ProductionProfile,
    load_production_profile,
)
from pdffast.config import PROVIDER_CONFIG_FILENAME, ROUTE_CANDIDATES_PATH, ParserConfig, configuration_directory
from pdffast.errors import (
    ConfigurationError,
    InputIdentityMismatchError,
    InputUnavailableError,
    PDFFastError,
    ParseCancelledError,
    ParseExecutionError,
    ProductionPreflightError,
    RunReservationError,
)
from pdffast.pipeline.artifacts import ArtifactPaths
from pdffast.pipeline.context import PipelineContext
from pdffast.pipeline.runner import run_core_pipeline
from pdffast.providers.runtime.profiles import decode_provider_config
from pdffast.providers.runtime.registry import ProviderRegistry
from pdffast.providers.normalizers.runtime import normalize_runtime_result
from pdffast.result import ParseResult
from pdffast.runtime import check_execution_budget, observe_parse
from pdffast.runtime_format import log_mode


def _bind_runtime_normalizer(registry, provider_configs):
    resolve = getattr(registry, "normalizer_for", None)
    if callable(resolve):
        return partial(
            normalize_runtime_result,
            normalizer_resolver=partial(resolve, provider_configs=provider_configs),
        )
    return partial(
        normalize_runtime_result,
        plugin_normalizer_paths=getattr(registry, "plugin_normalizers", None),
    )


def _validate_run_id(run_id: str) -> None:
    if (
        not isinstance(run_id, str)
        or not run_id
        or run_id in {".", ".."}
        or "/" in run_id
        or "\\" in run_id
        or "\x00" in run_id
    ):
        raise ConfigurationError("run_id must be a single safe directory name")


def _locked_run_marker(run_dir: Path) -> Path:
    return run_dir.parent / f".{run_dir.name}.pdffast-locked"


@contextmanager
def _reserve_ordinary_run(run_dir: Path):
    # 锁定目录本身，覆盖线程和进程；进程退出时由内核释放。
    try:
        fd = os.open(run_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise RunReservationError(f"cannot open run directory: {run_dir.name}") from exc
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            error = RunReservationError(f"cannot reserve run directory: {run_dir.name}")
            error.run_id = run_dir.name
            raise error from exc
        yield
    finally:
        os.close(fd)


@dataclass
class ParseService:
    config: ParserConfig

    def parse(self, pdf_path: Path, *, run_id: str = "parse", case_id: str | None = None) -> ParseResult:
        deadline = monotonic() + self.config.max_wall_seconds
        _validate_run_id(run_id)
        log_mode()
        check_execution_budget(deadline)
        # 对 output_root 只做一次路径处理，目录预留和 PipelineContext
        # 构建都使用同一路径。只调用 Path.resolve() 时，
        # 路径开头的波浪号不会被展开。
        output_root = Path(self.config.output_root).expanduser().resolve()
        if self.config.provider_profile is not None:
            return self._parse_locked(
                pdf_path, run_id=run_id, case_id=case_id, output_root=output_root, deadline=deadline,
            )
        run_path = output_root / run_id
        if run_path.is_symlink():
            raise ConfigurationError(f"run directory cannot be a symlink: {run_id}")
        run_dir = run_path.resolve()
        if run_dir.parent != output_root:
            raise ConfigurationError(f"run directory escapes output root: {run_id}")
        run_dir.mkdir(parents=True, exist_ok=True)
        marker = _locked_run_marker(run_dir)
        if marker.exists() or marker.is_symlink():
            raise ConfigurationError(f"cannot reuse a locked run directory: {run_id}")
        paths = ArtifactPaths.for_run(run_dir)
        with _reserve_ordinary_run(run_dir), observe_parse(
            run_id,
            log_path=paths.diagnostics.pipeline_log if self.config.capture_output else None,
        ):
            # 同名重跑时先撤下旧清单。验收前的输入信息只写入审计文件。
            paths.result.manifest_json.unlink(missing_ok=True)
            metadata = _fingerprint(Path(pdf_path))
            check_execution_budget(deadline, stage="input_validation")
            paths.result.dir.mkdir(parents=True, exist_ok=True)
            paths.result.audit_json.write_text(
                json.dumps({"run_id": run_id, "status": "NOT_RUN", "input": metadata}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            return self._parse(
                pdf_path, run_id=run_id, case_id=case_id, input_metadata=metadata,
                output_root=output_root, deadline=deadline,
            )

    def parse_request(
        self, pdf_path: Path, request: Mapping[str, Any], *, case_id: str | None = None,
    ) -> ParseResult:
        deadline = monotonic() + self.config.max_wall_seconds
        run_id = request.get("run_id") if isinstance(request, Mapping) else None
        try:
            normalized = validate_execution_request(request)
            if self.config.provider_profile is None:
                raise ConfigurationError("versioned execution requests require a locked Production Profile")
            log_mode()
            check_execution_budget(deadline)
            try:
                output_root = Path(self.config.output_root).expanduser().resolve()
            except (OSError, RuntimeError) as exc:
                raise RunReservationError("cannot resolve the run output root") from exc
            return self._parse_locked(
                pdf_path,
                run_id=normalized["run_id"],
                case_id=case_id,
                output_root=output_root,
                execution_request=normalized, deadline=deadline,
            )
        except (PDFFastError, ParseCancelledError) as exc:
            exc.run_id = run_id
            raise

    def _parse_locked(
        self,
        pdf_path: Path,
        *,
        run_id: str,
        case_id: str | None,
        output_root: Path,
        deadline: float,
        execution_request: dict[str, Any] | None = None,
    ) -> ParseResult:
        metadata = None
        if execution_request is not None:
            source = Path(pdf_path)
            try:
                is_file = source.is_file()
            except OSError:
                is_file = False
            if not is_file:
                raise InputUnavailableError({"fingerprint_status": "FAILED", "byte_size": None})
            metadata = _fingerprint(source)
            check_execution_budget(deadline, stage="input_validation")
            if metadata["status"] != "COMPLETE" or not metadata.get("byte_size"):
                raise InputUnavailableError({
                    "fingerprint_status": metadata["status"],
                    "byte_size": metadata.get("byte_size"),
                })
            expected = execution_request["input"]["sha256"]
            if metadata["sha256"] != expected:
                raise InputIdentityMismatchError(expected, metadata["sha256"])

        try:
            snapshot = load_production_profile(self.config)
        except ConfigurationError as exc:
            exc.stage = "production_preflight"
            raise
        run_dir = output_root / run_id
        if run_dir.exists() or run_dir.is_symlink():
            raise RunReservationError(f"locked run directory already exists: {run_id}")
        check_execution_budget(deadline, stage="production_preflight")
        report = preflight_snapshot(snapshot, self.config, deadline=deadline)
        check_execution_budget(deadline, stage="production_preflight")
        if report["status"] != "PASS":
            raise ProductionPreflightError(report)
        marker = _locked_run_marker(run_dir)
        try:
            run_dir.parent.mkdir(parents=True, exist_ok=True)
            marker.touch(exist_ok=False)
        except FileExistsError as exc:
            raise RunReservationError(f"locked run directory already reserved: {run_id}") from exc
        except OSError as exc:
            raise RunReservationError(f"cannot reserve locked run directory: {run_id}") from exc
        try:
            run_dir.mkdir(exist_ok=False)
        except OSError as exc:
            try:
                marker.unlink(missing_ok=True)
            except OSError as cleanup:
                exc.add_note(f"Reservation marker cleanup failed: {type(cleanup).__name__}")
            raise RunReservationError(f"cannot reserve locked run directory: {run_id}") from exc
        if metadata is None:
            metadata = _fingerprint(Path(pdf_path))
            check_execution_budget(deadline, stage="input_validation")
            if metadata["status"] != "COMPLETE":
                raise ParseExecutionError("Unable to fingerprint locked parse input", run_dir=run_dir)
        return self._parse(
            pdf_path, run_id=run_id, case_id=case_id, input_metadata=metadata,
            output_root=output_root, locked=snapshot, production_identity=report,
            execution_request=execution_request, deadline=deadline,
        )

    def _parse(
        self, pdf_path: Path, *, run_id: str, case_id: str | None, input_metadata: dict,
        output_root: Path, deadline: float, locked: ProductionProfile | None = None,
        production_identity: dict | None = None, execution_request: dict[str, Any] | None = None,
    ) -> ParseResult:
        config = self.config
        if config.provider_profile is not None and locked is None:
            raise ConfigurationError("provider_profile requires a verified locked snapshot")
        project_root = Path(config.project_root or Path(__file__).resolve().parents[2]).expanduser().resolve()
        config_dir = configuration_directory(config.project_root)
        providers_path = (
            Path(config.provider_config_path).expanduser().resolve()
            if config.provider_config_path is not None
            else config_dir.joinpath(PROVIDER_CONFIG_FILENAME)
        )
        candidates_path = config_dir.joinpath(*ROUTE_CANDIDATES_PATH.parts)
        provider_configs = config.provider_configs
        registry = config.registry
        normalizer = config.normalizer
        provider_chain_overrides = config.provider_chain_overrides
        if locked is not None:
            project_root = locked.root
            provider_configs = locked.configs
            registry = locked.registry
            normalizer = _bind_runtime_normalizer(registry, provider_configs)
            provider_chain_overrides = locked.chains
        elif provider_configs is None or registry is None or normalizer is None:
            try:
                payload = decode_provider_config(providers_path.read_bytes())
                if provider_configs is None:
                    provider_configs = payload["providers"]
                if registry is None:
                    plugins = config.provider_plugins if config.provider_plugins is not None else payload.get("plugins", {})
                    registry = ProviderRegistry(base_dir=project_root, plugins=plugins)
                if normalizer is None:
                    normalizer = _bind_runtime_normalizer(registry, provider_configs)
                if provider_chain_overrides is None:
                    provider_chain_overrides = payload.get("provider_chain_overrides")
            except (OSError, KeyError, TypeError, ValueError) as exc:
                raise ConfigurationError(f"无法加载 Provider 配置：{providers_path}: {exc}") from exc
        context = PipelineContext.create(
            project_root=project_root,
            pdf=Path(pdf_path),
            output_root=output_root,
            run_id=run_id,
            case_id=case_id,
            page_dpi=config.page_dpi,
            region_dpi=config.region_dpi,
            rapidocr_workers=config.rapidocr_workers,
            table_mode=config.table_mode,
            output_mode=config.output_mode,
            capture_output=config.capture_output,
            max_wall_seconds=config.max_wall_seconds,
            providers_path=Path(str(providers_path)),
            route_candidates_path=Path(str(candidates_path)),
        )
        context = replace(
            context,
            input_metadata=input_metadata,
            defer_result_manifest=locked is not None,
            execution_request=execution_request,
            execution_deadline=deadline,
        )
        return run_core_pipeline(
            context,
            provider_configs=provider_configs,
            registry=registry,
            normalizer=normalizer,
            provider_chain_overrides=provider_chain_overrides,
            execute_providers=True,
            locked_profile=locked,
            production_identity=production_identity,
        )
