"""面向调用方的 PDFFast 运行配置。"""

from __future__ import annotations

from dataclasses import dataclass, field
from importlib.resources import files
from importlib.resources.abc import Traversable
from math import isfinite
from pathlib import Path
from typing import Any, Literal

from .errors import ConfigurationError

OutputMode = Literal["minimal", "diagnostic", "full"]
DEFAULT_MAX_WALL_SECONDS = 1800.0
PROVIDER_CONFIG_FILENAME = "providers.json"
ROUTE_CANDIDATES_PATH = Path("frozen/stage9_route_candidates_prod_v001.json")

_EXAMPLE_PROFILES = {"production.candidate.json", "production.quality.json"}


def configuration_directory(project_root: Path | None) -> Traversable:
    """显式指定项目根目录时读本地配置，否则读随包安装的默认资源。"""
    if project_root is None:
        return files("pdffast.resources.configs")
    return Path(project_root).expanduser().resolve() / "configs"


def resolve_profile_path(profile: Path) -> Path:
    """读取显式路径，兼容仓库中已归类到 examples 的旧路径。"""
    path = Path(profile).expanduser().resolve()
    if path.parent.parts[-2:] == ("configs", "profiles") and path.name in _EXAMPLE_PROFILES and not path.exists():
        example = path.parent / "examples" / path.name
        if example.is_file():
            return example
    return path


def validate_max_wall_seconds(value: object) -> None:
    """确保时限可以与单调时钟时间相加。"""
    if not isinstance(value, bool) and isinstance(value, (int, float)):
        try:
            if value > 0 and isfinite(value):
                return
        except OverflowError:
            pass
    raise ConfigurationError("max_wall_seconds 必须是有限的正数")


def validate_runtime_options(page_dpi: object, region_dpi: object, workers: object, capture: object) -> None:
    for name, value in (("page_dpi", page_dpi), ("region_dpi", region_dpi)):
        if type(value) is not int or value <= 0:
            raise ConfigurationError(f"{name} 必须是正整数")
    if type(workers) is not int or workers != 1:
        raise ConfigurationError("rapidocr_workers 目前只支持 1")
    if type(capture) is not bool:
        raise ConfigurationError("capture_output 必须是布尔值")


@dataclass(frozen=True)
class ParserConfig:
    """解析器配置；默认适合普通业务调用。"""

    project_root: Path | None = None
    output_root: Path = Path("outputs")
    output_mode: OutputMode = "minimal"
    capture_output: bool = True
    page_dpi: int = 200
    region_dpi: int = 300
    rapidocr_workers: int = 1
    table_mode: str = "auto"
    provider_configs: dict[str, dict[str, Any]] | None = field(default=None)
    registry: Any | None = None
    normalizer: Any | None = None
    provider_plugins: dict[str, dict[str, str]] | None = None
    provider_chain_overrides: dict[str, list[str]] | None = None
    provider_profile: Path | None = None
    max_wall_seconds: float = DEFAULT_MAX_WALL_SECONDS
    provider_config_path: Path | None = None

    def __post_init__(self) -> None:
        if self.provider_config_path is not None and any(
            option is not None for option in (
                self.provider_configs, self.provider_plugins, self.provider_chain_overrides,
            )
        ):
            raise ConfigurationError("provider_config_path 不能与独立的 Provider 配置、插件或路由覆盖同时使用")
        if self.output_mode not in {"minimal", "diagnostic", "full"}:
            raise ConfigurationError(
                f"output_mode 必须是 minimal、diagnostic 或 full，实际为 {self.output_mode!r}"
            )
        validate_runtime_options(self.page_dpi, self.region_dpi, self.rapidocr_workers, self.capture_output)
        if self.table_mode not in {"off", "auto", "all"}:
            raise ConfigurationError("table_mode 必须是 off、auto 或 all")
        validate_max_wall_seconds(self.max_wall_seconds)

