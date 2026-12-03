"""PDFFast 的公开解析入口，与传输方式无关。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pdffast.application.parse_service import ParseService
from pdffast.config import DEFAULT_MAX_WALL_SECONDS, ParserConfig
from pdffast.errors import ConfigurationError, is_execution_run_id
from pdffast.result import ParseResult


@dataclass
class PDFFastParser:
    """解析 PDF 的公开入口。"""

    config: ParserConfig | None = None
    project_root: Path | None = None
    output_root: Path = Path("outputs")
    output_mode: str = "minimal"
    capture_output: bool = True
    provider_configs: dict[str, dict[str, Any]] | None = None
    registry: Any | None = None
    normalizer: Any | None = None
    provider_plugins: dict[str, dict[str, str]] | None = None
    provider_chain_overrides: dict[str, list[str]] | None = None
    provider_profile: Path | None = None
    max_wall_seconds: float = DEFAULT_MAX_WALL_SECONDS
    provider_config_path: Path | None = None

    def _resolved_config(self) -> ParserConfig:
        config = self.config
        if config is not None and self.provider_config_path is not None:
            raise ConfigurationError("使用 ParserConfig 时，请在配置对象中指定 provider_config_path")
        if config is not None and (
            self.provider_profile is not None
            or config.provider_profile is not None and any(
                value is not None for value in (
                    self.project_root, self.provider_configs, self.registry, self.normalizer,
                    self.provider_plugins, self.provider_chain_overrides,
                )
            )
        ):
            raise ConfigurationError("provider_profile cannot be split between config and facade options")
        if config is None:
            config = ParserConfig(
                project_root=self.project_root,
                output_root=self.output_root,
                output_mode=self.output_mode,
                capture_output=self.capture_output,
                provider_configs=self.provider_configs,
                registry=self.registry,
                normalizer=self.normalizer,
                provider_plugins=self.provider_plugins,
                provider_chain_overrides=self.provider_chain_overrides,
                provider_profile=self.provider_profile,
                max_wall_seconds=self.max_wall_seconds,
                provider_config_path=self.provider_config_path,
            )
        return config

    def parse(self, pdf_path: Path, *, run_id: str = "parse", case_id: str | None = None) -> ParseResult:
        return ParseService(config=self._resolved_config()).parse(pdf_path, run_id=run_id, case_id=case_id)

    def parse_request(
        self, pdf_path: Path, request: Mapping[str, Any], *, case_id: str | None = None,
    ) -> ParseResult:
        """使用部署环境锁定的生产配置执行带版本的请求。"""
        try:
            config = self._resolved_config()
        except ConfigurationError as exc:
            run_id = request.get("run_id") if isinstance(request, Mapping) else None
            if is_execution_run_id(run_id):
                exc.run_id = run_id
            raise
        return ParseService(config=config).parse_request(pdf_path, request, case_id=case_id)
