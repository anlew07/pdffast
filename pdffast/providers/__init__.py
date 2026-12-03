"""服务商运行时契约与按需加载的适配器注册表。"""

from .base import Provider, ProviderPreflight, ProviderTask, RawProviderResult
from .registry import ProviderRegistry

__all__ = [
    "Provider",
    "ProviderPreflight",
    "ProviderRegistry",
    "ProviderTask",
    "RawProviderResult",
]
