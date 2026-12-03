"""生产服务商配置档，读取时无需修改运行时或加载模型。

配置档选择启用的服务商集合并指定完整的能力路由链。
未指定配置档时沿用原有默认策略。
"""

from __future__ import annotations

import json
from copy import deepcopy
from math import isfinite
from pathlib import Path
from typing import Any, Mapping

from pdffast.config import resolve_profile_path

REQUIRED_ROUTES = frozenset({
    "PAGE_DOCUMENT_OCR",
    "PAGE_DOCUMENT_LAYOUT_PARSE",
    "REGION_MULTIMODAL_PARSE",
    "INLINE_CONTEXT_PARSE",
})


class ProviderProfileError(ValueError):
    """无法安全地将该配置档应用到生产服务商注册表。"""


def load_provider_profile(path: Path) -> dict[str, Any]:
    """读取本地可信配置档，拒绝来自 PDF 的路径。"""
    try:
        return decode_config_json(resolve_profile_path(path).read_bytes())
    except (OSError, ProviderProfileError) as exc:
        raise ProviderProfileError(f"unable to read Provider profile {path}: {exc}") from exc


def decode_config_json(raw: bytes) -> dict[str, Any]:
    """解码单个 JSON 对象，拒绝重复键和非有限数字。"""
    def unique_object(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ProviderProfileError(f"duplicate config JSON key: {key}")
            value[key] = item
        return value

    def reject_constant(value: str) -> None:
        raise ProviderProfileError(f"invalid JSON number: {value}")

    def finite_float(value: str) -> float:
        number = float(value)
        if not isfinite(number):
            reject_constant(value)
        return number

    try:
        data = json.loads(
            raw, object_pairs_hook=unique_object, parse_constant=reject_constant, parse_float=finite_float,
        )
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ProviderProfileError(f"invalid config JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ProviderProfileError("config must be a JSON object")
    return data


def decode_provider_config(raw: bytes) -> dict[str, Any]:
    """读取 Provider 注册表和可选的普通运行路由覆盖。"""
    data = decode_config_json(raw)
    providers = data.get("providers")
    if not isinstance(providers, dict) or any(not isinstance(item, dict) for item in providers.values()):
        raise ProviderProfileError("providers must be an object of Provider configuration objects")
    if not isinstance(data.get("plugins", {}), dict):
        raise ProviderProfileError("plugins must be an object")
    overrides = data.get("provider_chain_overrides")
    if overrides is not None and not isinstance(overrides, dict):
        raise ProviderProfileError("provider_chain_overrides must be an object")
    return data


def apply_production_profile(
    provider_configs: Mapping[str, dict[str, Any]],
    profile: Mapping[str, Any],
) -> tuple[dict[str, dict[str, Any]], dict[str, list[str]]]:
    """返回新的配置和路由覆盖值，保持调用方数据原样。

    要求提供所有路由，避免禁用服务商后仍在生产环境启用写死的回退候选。
    各路由的职责和验收规则保持一致。
    """
    if not isinstance(profile, Mapping):
        raise ProviderProfileError("profile must be an object")
    if profile.get("schema_version") != "1.0":
        raise ProviderProfileError("profile schema_version must be 1.0")
    if not isinstance(profile.get("name"), str) or not profile["name"].strip():
        raise ProviderProfileError("profile must have a nonempty name")

    enabled = profile.get("enabled_providers")
    if (
        not isinstance(enabled, list) or not enabled or len(enabled) > 10
        or any(not isinstance(name, str) or not name.strip() for name in enabled)
        or len(enabled) != len(set(enabled))
    ):
        raise ProviderProfileError("enabled_providers must have 1–10 distinct names")
    if not isinstance(provider_configs, Mapping):
        raise ProviderProfileError("provider_configs must be a mapping")

    unknown = set(enabled) - set(provider_configs)
    if unknown:
        raise ProviderProfileError(f"unknown enabled Provider(s): {sorted(unknown)}")

    chains = profile.get("chains")
    if not isinstance(chains, dict) or set(chains) != REQUIRED_ROUTES:
        missing = sorted(REQUIRED_ROUTES - set(chains or {}) if isinstance(chains, dict) else REQUIRED_ROUTES)
        extra = sorted(set(chains) - REQUIRED_ROUTES) if isinstance(chains, dict) else []
        raise ProviderProfileError(f"production profile must define all four routes; missing={missing}; unknown={extra}")

    allowed = set(enabled)
    clean: dict[str, list[str]] = {}
    used: set[str] = set()
    for route in sorted(REQUIRED_ROUTES):
        names = chains[route]
        if (
            not isinstance(names, list) or not names or len(names) > 10
            or any(not isinstance(x, str) or not x.strip() for x in names)
            or len(names) != len(set(names))
        ):
            raise ProviderProfileError(f"{route}: chain must have 1–10 distinct Provider names")
        if not set(names) <= allowed:
            raise ProviderProfileError(f"{route}: references disabled/unknown Provider(s): {sorted(set(names) - allowed)}")
        clean[route] = list(names)
        used.update(names)
    if used != allowed:
        raise ProviderProfileError(f"enabled Providers unused by all routes: {sorted(allowed - used)}")

    configs = deepcopy(dict(provider_configs))
    for name, item in configs.items():
        if not isinstance(item, dict):
            raise ProviderProfileError(f"{name}: provider config must be an object")
        item["runtime_enabled"] = name in allowed
    return configs, clean
