from __future__ import annotations

import importlib
import json
import os
import string
from collections import ChainMap
from collections.abc import Callable, Mapping
from hashlib import sha256
from pathlib import Path
from typing import Any, Protocol

from ..base import Provider
from .assets import asset_stat_identity, validate_asset_stat_snapshot

ProviderFactory = Callable[[str, dict[str, Any]], Provider]


PRODUCTION_PROVIDER_NAMES = frozenset(
    {
        "rapidocr_ch_light",
        "paddleocr_v5_mobile",
        "paddleocr_vl_16",
        "mineru_local",
        "marker_local",
        "docling_local",
    }
)


class ProviderNormalizer(Protocol):
    def __call__(
        self,
        *,
        result: dict[str, Any],
        manifest_task: dict[str, Any],
        manifest_path: Path,
        result_path: Path,
        known_hashes: Mapping[str, str] | None = None,
    ) -> dict[str, Any]: ...


_DEFAULT_ENTRYPOINTS = {
    "rapidocr": (
        "pdffast.providers.adapters.rapidocr:RapidOCRProvider",
        "pdffast.providers.normalizers.rapidocr:normalize_rapidocr",
    ),
    "paddleocr_text": (
        "pdffast.providers.adapters.paddleocr:PaddleOCRTextProvider",
        "pdffast.providers.normalizers.paddle_text:normalize_paddleocr_v5_mobile",
    ),
    "paddleocr_vl": (
        "pdffast.providers.adapters.paddleocr:PaddleOCRVLProvider",
        "pdffast.providers.normalizers.paddle_layout:normalize_paddleocr_vl_16",
    ),
    "docling_worker": (
        "pdffast.providers.adapters.docling:DoclingProvider",
        "pdffast.providers.normalizers.docling:normalize_docling",
    ),
    "mineru_worker": (
        "pdffast.providers.adapters.mineru:MinerUProvider",
        "pdffast.providers.normalizers.mineru:normalize_mineru",
    ),
    "marker_worker": (
        "pdffast.providers.adapters.marker:MarkerProvider",
        "pdffast.providers.normalizers.marker:normalize_marker",
    ),
}

DEFAULT_ADAPTER_PATHS = {kind: factory for kind, (factory, _) in _DEFAULT_ENTRYPOINTS.items()}
DEFAULT_NORMALIZER_PATHS = {
    kind: normalizer for kind, (_, normalizer) in _DEFAULT_ENTRYPOINTS.items()
}


class ProviderConfigurationError(ValueError):
    """生产服务商配置无效的基础异常。"""


class ProviderDisabledError(ProviderConfigurationError):
    """生产策略选择了运行时已禁用的服务商时抛出。"""


class UnknownProviderKindError(ProviderConfigurationError):
    """配置指定了生产环境尚未支持的适配器类型时抛出。"""


class ProviderClosureError(ProviderConfigurationError):
    """执行前无法解析策略引用时抛出。"""


def _load_factory(path: str) -> ProviderFactory:
    module_name, separator, attribute = path.partition(":")
    if not separator or not module_name or not attribute:
        raise ProviderConfigurationError(f"Invalid Provider factory path: {path}")
    module = importlib.import_module(module_name)
    factory = getattr(module, attribute)
    if not callable(factory):
        raise ProviderConfigurationError(f"Provider entrypoint is not callable: {path}")
    return factory


def load_normalizer(path: str) -> ProviderNormalizer:
    module_name, separator, attribute = path.partition(":")
    if not separator or not module_name or not attribute:
        raise ValueError(f"invalid plugin normalizer entrypoint: {path!r}")
    normalizer = getattr(importlib.import_module(module_name), attribute)
    if not callable(normalizer):
        raise TypeError(f"plugin normalizer is not callable: {path}")
    return normalizer


def _policy_provider_names(policy: dict[str, Any]) -> frozenset[str]:
    tasks = policy.get("tasks")
    if not isinstance(tasks, list):
        raise ProviderClosureError("runtime policy must contain tasks[]")
    names: set[str] = set()
    for task in tasks:
        if not isinstance(task, dict):
            raise ProviderClosureError("runtime policy tasks must be objects")
        task_id = str(task.get("task_id") or "<unknown>")
        chain = task.get("provider_chain")
        if not isinstance(chain, list) or not chain:
            raise ProviderClosureError(f"task={task_id}: provider_chain is empty")
        if len(chain) > 10:
            raise ProviderClosureError(f"task={task_id}: provider_chain exceeds 10 candidates")
        for entry in chain:
            name = str(entry.get("provider") or "") if isinstance(entry, dict) else ""
            if not name:
                raise ProviderClosureError(
                    f"task={task_id}: provider_chain contains an invalid entry"
                )
            names.add(name)
    return frozenset(names)


def validate_runtime_provider_closure(
    policy: dict[str, Any],
    provider_configs: Mapping[str, dict[str, Any]],
    *,
    registry: Any | None = None,
    locked_routes: Mapping[str, list[str]] | None = None,
) -> frozenset[str]:
    """验证所有策略引用，再创建服务商或产物。"""
    names = _policy_provider_names(policy)
    if locked_routes is not None:
        for task in policy["tasks"]:
            chain = [entry["provider"] for entry in task["provider_chain"]]
            expected = locked_routes.get(task.get("capability_route"))
            if not expected or chain != expected:
                raise ProviderClosureError(f"task={task.get('task_id')}: chain differs from locked capability route")
    errors: list[str] = []
    text_only: set[str] = set()
    supports = getattr(registry, "supports", None)
    normalizer_entrypoint = getattr(registry, "normalizer_entrypoint", None)
    for name in sorted(names):
        config = provider_configs.get(name)
        if not isinstance(config, dict):
            errors.append(f"{name}: missing from runtime registry")
            continue
        if config.get("runtime_enabled") is not True:
            errors.append(f"{name}: runtime-disabled")
            continue
        kind = str(config.get("kind") or "")
        allowed = (
            bool(supports(name, kind))
            if callable(supports)
            else name in PRODUCTION_PROVIDER_NAMES and kind in DEFAULT_ADAPTER_PATHS
        )
        if not allowed:
            errors.append(f"{name}: unsupported production adapter kind={kind!r}")
        elif kind in {"rapidocr", "paddleocr_text"} and (
            registry is None or (
                callable(normalizer_entrypoint)
                and normalizer_entrypoint(name, kind) == DEFAULT_NORMALIZER_PATHS[kind]
            )
        ):
            text_only.add(name)
    for task in policy["tasks"]:
        channels = (task.get("output_contract") or {}).get("required_structure_channels_any") or []
        if not channels or not set(channels) <= {"reading_blocks", "tables"}:
            continue
        for entry in task["provider_chain"]:
            name = entry["provider"]
            if name in text_only:
                route = task.get("capability_route") or task["task_id"]
                message = f"{route}: {name} cannot emit reading_blocks or tables"
                if message not in errors:
                    errors.append(message)
    if errors:
        raise ProviderClosureError("; ".join(errors))
    return names


class ProviderRegistry:
    def __init__(
        self,
        *,
        factories: Mapping[str, ProviderFactory] | None = None,
        base_dir: Path | None = None,
        plugins: Mapping[str, Mapping[str, str]] | None = None,
        environment: Mapping[str, str] | None = None,
    ) -> None:
        self._factories = dict(factories or {})
        self._environment = environment
        self._base_dir = Path(base_dir).resolve() if base_dir is not None else None
        self._plugins: dict[str, dict[str, str]] = {}
        if plugins is not None and not isinstance(plugins, Mapping):
            raise ProviderConfigurationError("plugins must be a mapping")
        for name, entry in (plugins or {}).items():
            if not isinstance(name, str) or not name.isidentifier() or name in PRODUCTION_PROVIDER_NAMES:
                raise ProviderConfigurationError(f"invalid or reserved Provider plugin name: {name!r}")
            if not isinstance(entry, Mapping):
                raise ProviderConfigurationError(f"plugin {name}: definition must be an object")
            kind = entry.get("kind")
            factory = entry.get("factory")
            normalizer = entry.get("normalizer")
            if not isinstance(kind, str) or not kind:
                raise ProviderConfigurationError(f"plugin {name}: kind is required")
            for field, value in (("factory", factory), ("normalizer", normalizer)):
                if not isinstance(value, str) or not all(value.partition(":")[::2]):
                    raise ProviderConfigurationError(f"plugin {name}: invalid {field} entrypoint")
            self._plugins[name] = {"kind": kind, "factory": factory, "normalizer": normalizer}

    @property
    def plugin_normalizers(self) -> dict[str, str]:
        return {name: spec["normalizer"] for name, spec in self._plugins.items()}

    def supports(self, name: str, kind: str) -> bool:
        try:
            self._entrypoints(name, kind)
        except ProviderConfigurationError:
            return False
        return True

    def _entrypoints(self, name: str, kind: str) -> tuple[str, str]:
        plugin = self._plugins.get(name)
        if plugin is not None:
            if kind != plugin["kind"]:
                raise ProviderConfigurationError(
                    f"plugin {name}: configured kind={kind!r}, declared kind={plugin['kind']!r}"
                )
            return plugin["factory"], plugin["normalizer"]
        entrypoints = _DEFAULT_ENTRYPOINTS.get(kind)
        if entrypoints is not None and name.isidentifier():
            return entrypoints
        if name in PRODUCTION_PROVIDER_NAMES:
            raise UnknownProviderKindError(f"Unsupported Provider kind: {kind}")
        raise ProviderConfigurationError(f"Provider is outside the production closure: {name}")

    def normalizer_entrypoint(self, name: str, kind: str) -> str:
        """返回注册的结果规范化入口路径。"""
        return self._entrypoints(name, kind)[1]

    def normalizer_for(
        self,
        name: str,
        *,
        provider_configs: Mapping[str, dict[str, Any]],
    ) -> ProviderNormalizer:
        """根据可信配置中的类型选择规范化函数。"""
        config = provider_configs.get(name)
        if not isinstance(config, dict):
            raise ProviderClosureError(f"{name}: missing from runtime registry")
        if config.get("runtime_enabled") is not True:
            raise ProviderDisabledError(f"Provider runtime_enabled is not true: {name}")
        kind = str(config.get("kind") or "")
        return load_normalizer(self.normalizer_entrypoint(name, kind))

    def _resolve_path(self, raw_path: str, *, field: str) -> Path:
        if self._environment is None:
            expanded = os.path.expandvars(raw_path)
        else:
            root = {"PDFFAST_PROJECT_ROOT": str(self._base_dir)} if self._base_dir is not None else {}
            variables = ChainMap(root, self._environment)
            expanded = string.Template(raw_path).safe_substitute(variables)
            if string.Template(expanded).get_identifiers():
                raise ProviderConfigurationError(f"locked {field} contains an unresolved environment variable")
            if "HOME" in variables and (expanded == "~" or expanded.startswith("~/")):
                expanded = variables["HOME"] + expanded[1:]
        if "$PDFFAST_PROJECT_ROOT" in expanded:
            if self._base_dir is None:
                raise ProviderConfigurationError(
                    f"{field} requires a PDFFast project root: {raw_path}"
                )
            expanded = expanded.replace("$PDFFAST_PROJECT_ROOT", str(self._base_dir))
        path = Path(expanded).expanduser()
        if not path.is_absolute():
            if self._base_dir is None:
                raise ProviderConfigurationError(
                    f"relative {field} requires ProviderRegistry(base_dir=...): {raw_path}"
                )
            path = self._base_dir / path
        # 保留虚拟环境解释器的符号链接。
        # 若解析路径的最后一段，将调用缺少虚拟环境前缀的基础解释器。
        return Path(os.path.abspath(path))

    def _prepare_config(self, config: dict[str, Any]) -> dict[str, Any]:
        prepared = dict(config)
        python_executable = prepared.get("python_executable")
        if python_executable:
            prepared["python_executable"] = str(
                self._resolve_path(str(python_executable), field="python_executable")
            )

        for field in (
            "text_detection_model_dir",
            "text_recognition_model_dir",
            "layout_detection_model_dir",
            "vl_rec_model_dir",
            "model_dir",
            "model_asset_manifest",
        ):
            if prepared.get(field):
                prepared[field] = str(
                    self._resolve_path(str(prepared[field]), field=field)
                )

        missing: list[str] = []
        for raw_path in prepared.get("required_artifacts") or []:
            resolved = self._resolve_path(str(raw_path), field="required_artifact")
            if not resolved.exists():
                missing.append(str(resolved))
        if missing:
            raise ProviderConfigurationError(
                "missing required artifact(s): " + ", ".join(missing)
            )

        for raw_path in prepared.get("required_artifact_manifests") or []:
            manifest = self._resolve_path(
                str(raw_path), field="required_artifact_manifest"
            )
            if not manifest.is_file():
                missing.append(str(manifest))
                continue
            try:
                payload = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, KeyError) as exc:
                raise ProviderConfigurationError(
                    f"invalid required artifact manifest: {manifest}: {exc}"
                ) from exc
            if not isinstance(payload, dict) or "files" not in payload:
                raise ProviderConfigurationError(
                    f"invalid required artifact manifest: {manifest}"
                )
            references = payload["files"]
            if not isinstance(references, list):
                raise ProviderConfigurationError(
                    f"invalid required artifact manifest files[]: {manifest}"
                )
            for reference in references:
                relative = Path(str(reference))
                if (
                    not isinstance(reference, str)
                    or not reference
                    or relative.is_absolute()
                    or ".." in relative.parts
                ):
                    raise ProviderConfigurationError(
                        f"invalid required artifact manifest entry: {manifest}: {reference!r}"
                    )
                artifact = manifest.parent / relative
                if not artifact.is_file():
                    missing.append(str(artifact))

        for raw_root, references in (
            prepared.get("required_artifact_trees") or {}
        ).items():
            root = self._resolve_path(str(raw_root), field="required_artifact_tree")
            if not root.is_dir():
                missing.append(str(root))
                continue
            if not isinstance(references, list):
                raise ProviderConfigurationError(
                    f"invalid required artifact tree files[]: {root}"
                )
            for reference in references:
                relative = Path(str(reference))
                if (
                    not isinstance(reference, str)
                    or not reference
                    or relative.is_absolute()
                    or ".." in relative.parts
                ):
                    raise ProviderConfigurationError(
                        f"invalid required artifact tree entry: {root}: {reference!r}"
                    )
                artifact = root / relative
                if not artifact.is_file():
                    missing.append(str(artifact))
        if missing:
            raise ProviderConfigurationError(
                "missing required artifact(s): " + ", ".join(missing)
            )

        mismatched: list[str] = []
        bound_stats: dict[str, dict[str, int]] = {}
        bind_rapidocr = self._environment is not None and prepared.get("kind") == "rapidocr"
        for raw_path, expected in (
            prepared.get("required_artifact_sha256") or {}
        ).items():
            resolved = self._resolve_path(str(raw_path), field="required_artifact_sha256")
            if not resolved.is_file():
                missing.append(str(resolved))
                continue
            before = asset_stat_identity(resolved) if bind_rapidocr else None
            digest = sha256()
            with resolved.open("rb") as artifact:
                for chunk in iter(lambda: artifact.read(1024 * 1024), b""):
                    digest.update(chunk)
            actual = digest.hexdigest()
            if actual != str(expected).lower():
                mismatched.append(f"{resolved} expected={expected} actual={actual}")
            if before is not None:
                if asset_stat_identity(resolved) != before:
                    raise ProviderConfigurationError(f"模型文件在摘要校验过程中发生变化：{resolved}")
                bound_stats[str(resolved)] = before
        if missing:
            raise ProviderConfigurationError(
                "missing required artifact(s): " + ", ".join(missing)
            )
        if mismatched:
            raise ProviderConfigurationError(
                "required artifact sha256 mismatch: " + "; ".join(mismatched)
            )
        expected_manifest_sha = prepared.get("_pdffast_asset_manifest_sha256")
        manifest_path = prepared.get("model_asset_manifest")
        if expected_manifest_sha is not None:
            if not manifest_path or not Path(str(manifest_path)).is_file():
                raise ProviderConfigurationError("locked model asset manifest is missing")
            actual_manifest_sha = sha256(Path(str(manifest_path)).read_bytes()).hexdigest()
            if actual_manifest_sha != expected_manifest_sha:
                raise ProviderConfigurationError("locked model asset manifest changed after preflight")
        if bound_stats and prepared.get("_pdffast_asset_stat_snapshot") is None:
            prepared["_pdffast_asset_stat_snapshot"] = bound_stats
        try:
            validate_asset_stat_snapshot(prepared)
        except RuntimeError as exc:
            raise ProviderConfigurationError(str(exc)) from exc
        return prepared

    def create(self, name: str, config: dict[str, Any]) -> Provider:
        if config.get("runtime_enabled") is not True:
            raise ProviderDisabledError(
                f"Provider runtime_enabled is not true: {name}"
            )
        kind = str(config.get("kind") or "")
        factory_path, _ = self._entrypoints(name, kind)

        prepared = self._prepare_config(config)
        if self._environment is not None and kind in {"indra_worker", "mineru_worker", "rapidocr"}:
            prepared["runtime_environment"] = self._environment
        factory = self._factories.get(kind)
        if factory is None:
            factory = _load_factory(factory_path)
        provider = factory(name, prepared)
        actual_name = getattr(provider, "name", None)
        if actual_name != name:
            raise ProviderConfigurationError(
                f"Provider factory returned invalid name: expected={name!r}, actual={actual_name!r}"
            )
        for method in ("preflight", "initialize", "execute", "close"):
            if not callable(getattr(provider, method, None)):
                raise ProviderConfigurationError(
                    f"Provider factory returned {name!r} without callable {method}()"
                )
        return provider
