"""稳定的解析结果边界。"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .pipeline.context import PipelineContext


@dataclass(frozen=True)
class ParseResult(Mapping[str, Any]):
    """对业务调用方稳定的解析结果，同时兼容旧 mapping 访问。"""

    canonical: dict[str, Any]
    markdown: str
    audit: dict[str, Any]
    artifacts: dict[str, Path]
    production_manifest: dict[str, Any] | None = None
    parser_provenance: dict[str, Any] | None = None
    execution_contract: dict[str, Any] | None = None

    @classmethod
    def from_pipeline(cls, context: PipelineContext, payload: dict[str, Any]) -> "ParseResult":
        a = context.artifacts
        artifacts: dict[str, Path] = {
            "result_dir": a.result_dir,
            "result_document": a.result_document,
            "result_markdown": a.result_markdown,
            "result_audit": a.result_audit,
            "result_manifest": a.result_manifest,
        }
        if context.output_mode in {"diagnostic", "full"}:
            artifacts["pipeline_log"] = a.pipeline_log
        if context.output_mode == "full":
            artifacts.update(a.as_dict())
        if payload.get("execution_contract") is not None:
            artifacts.update({
                "production_execution_manifest": a.providers.production_manifest,
                "selected_prediction_index": a.providers.selected_index,
                "runtime_escalation_policy": a.observability.execution_plan,
                "selected_predictions_dir": a.providers.selected_dir,
            })
        return cls(
            canonical=payload["canonical"],
            markdown=str(payload["markdown"]),
            audit=payload["structure_audit"],
            artifacts=artifacts,
            production_manifest=payload.get("production_manifest"),
            parser_provenance=payload.get("parser_provenance"),
            execution_contract=payload.get("execution_contract"),
        )

    def __getitem__(self, key: str) -> Any:
        values = {
            "canonical": self.canonical,
            "markdown": self.markdown,
            "structure_audit": self.audit,
            "production_manifest": self.production_manifest,
            "parser_provenance": self.parser_provenance,
            "execution_contract": self.execution_contract,
            **self.artifacts,
        }
        return values[key]

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def __iter__(self) -> Iterator[str]:
        return iter((
            "canonical", "markdown", "structure_audit", "production_manifest",
            "parser_provenance", "execution_contract", *self.artifacts,
        ))

    def __len__(self) -> int:
        return sum(1 for _ in self)
