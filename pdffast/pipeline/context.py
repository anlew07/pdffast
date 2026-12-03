"""单次 PDFFast 流水线运行的不可变配置。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pdffast.config import (
    PROVIDER_CONFIG_FILENAME, ROUTE_CANDIDATES_PATH, OutputMode, validate_max_wall_seconds,
    validate_runtime_options,
)
from pdffast.pipeline.artifacts import ArtifactPaths


@dataclass(frozen=True)
class PipelineContext:
    project_root: Path
    pdf: Path
    output_root: Path
    run_id: str
    case_id: str
    run_dir: Path
    providers: Path
    route_candidates: Path
    page_dpi: int
    region_dpi: int
    rapidocr_workers: int
    table_mode: str
    artifacts: ArtifactPaths
    output_mode: OutputMode = "minimal"
    capture_output: bool = True
    input_metadata: dict = field(default_factory=dict)
    defer_result_manifest: bool = False
    execution_request: dict[str, Any] | None = None
    max_wall_seconds: float | None = None
    execution_deadline: float | None = None

    def __post_init__(self) -> None:
        validate_runtime_options(self.page_dpi, self.region_dpi, self.rapidocr_workers, self.capture_output)
        if self.max_wall_seconds is not None:
            validate_max_wall_seconds(self.max_wall_seconds)

    @classmethod
    def create(
        cls,
        *,
        project_root: Path,
        pdf: Path,
        output_root: Path,
        run_id: str,
        case_id: str | None,
        page_dpi: int,
        region_dpi: int,
        rapidocr_workers: int,
        table_mode: str,
        output_mode: OutputMode = "minimal",
        capture_output: bool = True,
        providers_path: Path | None = None,
        route_candidates_path: Path | None = None,
        max_wall_seconds: float | None = None,
    ) -> "PipelineContext":
        if table_mode not in {"off", "auto", "all"}:
            raise ValueError("table_mode must be one of: off, auto, all")
        if output_mode not in {"minimal", "diagnostic", "full"}:
            raise ValueError("output_mode must be one of: minimal, diagnostic, full")

        root = Path(project_root).resolve()
        source_pdf = Path(pdf).resolve()
        resolved_output = Path(output_root).resolve()
        raw_case_id = case_id if case_id is not None else source_pdf.stem
        safe_case_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw_case_id)
        run_dir = resolved_output / run_id

        return cls(
            project_root=root,
            pdf=source_pdf,
            output_root=resolved_output,
            run_id=run_id,
            case_id=safe_case_id,
            run_dir=run_dir,
            providers=Path(providers_path).resolve() if providers_path else root / "configs" / PROVIDER_CONFIG_FILENAME,
            route_candidates=(Path(route_candidates_path).resolve() if route_candidates_path else root / "configs" / ROUTE_CANDIDATES_PATH),
            page_dpi=page_dpi,
            region_dpi=region_dpi,
            rapidocr_workers=rapidocr_workers,
            table_mode=table_mode,
            artifacts=ArtifactPaths.for_run(run_dir),
            output_mode=output_mode,
            capture_output=capture_output,
            max_wall_seconds=max_wall_seconds,
        )
