import json
from pathlib import Path
from types import SimpleNamespace

import pytest


PRODUCTION_NAMES = {
    "rapidocr_ch_light",
    "paddleocr_v5_mobile",
    "paddleocr_vl_16",
    "mineru_local",
    "marker_local",
    "docling_local",
    "indra_local",
}

PRODUCTION_KINDS = {
    "rapidocr",
    "paddleocr_text",
    "paddleocr_vl",
    "mineru_worker",
    "marker_worker",
    "docling_worker",
}


def _provider(name, config):
    return SimpleNamespace(
        name=name,
        config=config,
        preflight=lambda: None,
        initialize=lambda: None,
        execute=lambda task: None,
        close=lambda: None,
    )


def _config(name: str, kind: str, *, runtime: bool, benchmark: bool) -> dict:
    return {
        "runtime_enabled": runtime,
        "benchmark_enabled": benchmark,
        "kind": kind,
        "name_for_test": name,
    }


def _policy(*providers: str) -> dict:
    return {
        "tasks": [
            {
                "task_id": "task-1",
                "provider_chain": [{"provider": name} for name in providers],
            }
        ]
    }


def test_production_config_contains_exact_runtime_closure_and_explicit_flags() -> None:
    config = json.loads(Path("configs/providers.json").read_text(encoding="utf-8"))
    providers = config["providers"]

    assert set(providers) == PRODUCTION_NAMES
    assert "pp_structure_v3_light" not in providers
    for provider in providers.values():
        assert provider["runtime_enabled"] is True
        assert isinstance(provider["benchmark_enabled"], bool)
        assert "enabled" not in provider

    for name in ("mineru_local", "marker_local", "docling_local"):
        assert providers[name]["env"]["HF_HUB_OFFLINE"] == "1"
        assert providers[name]["env"]["TRANSFORMERS_OFFLINE"] == "1"
        assert providers[name]["required_artifacts"]
    for name in ("paddleocr_v5_mobile", "paddleocr_vl_16"):
        assert providers[name]["required_artifacts"]
    for name in ("rapidocr_ch_light", "docling_local"):
        assert len(providers[name]["required_artifact_sha256"]) == 3
    assert len(providers["marker_local"]["process_sentinel_paths"]) == 3
    assert len(providers["marker_local"]["required_artifact_manifests"]) == 1
    assert providers["marker_local"]["force_child_process_group"] is True
    for name in (
        "paddleocr_v5_mobile",
        "paddleocr_vl_16",
        "mineru_local",
        "docling_local",
    ):
        assert providers[name]["required_artifact_trees"]
    assert "${PDFFAST_WORKER_ID}" in providers["marker_local"]["env"]["HOME"]


def test_registry_declares_only_production_adapter_kinds() -> None:
    from pdffast.providers.registry import DEFAULT_ADAPTER_PATHS

    assert set(DEFAULT_ADAPTER_PATHS) == PRODUCTION_KINDS
    assert "pp_structure_v3" not in DEFAULT_ADAPTER_PATHS


def test_builtin_production_providers_resolve_without_optional_imports() -> None:
    from pdffast.providers.registry import ProviderRegistry

    providers = json.loads(
        Path("configs/providers.json").read_text(encoding="utf-8")
    )["providers"]
    factories = {
        kind: _provider
        for kind in PRODUCTION_KINDS
    }
    registry = ProviderRegistry(factories=factories, base_dir=Path.cwd())

    # This test checks kind routing; artifact gates have dedicated tests below.
    routing_configs = {
        name: {
            "runtime_enabled": config["runtime_enabled"],
            "kind": config["kind"],
        }
        for name, config in providers.items()
        if config["kind"] in PRODUCTION_KINDS
    }

    for name, config in routing_configs.items():
        provider = registry.create(name, config)
        assert (provider.name, provider.config["kind"]) == (name, config["kind"])


def test_registry_resolves_worker_python_relative_to_explicit_base_dir(
    tmp_path: Path,
) -> None:
    from pdffast.providers.registry import ProviderRegistry

    registry = ProviderRegistry(
        factories={"docling_worker": _provider},
        base_dir=tmp_path,
    )
    config = _config(
        "docling_local", "docling_worker", runtime=True, benchmark=True
    )
    config["python_executable"] = ".venv-docling/bin/python"

    resolved = registry.create("docling_local", config)

    assert resolved.config["python_executable"] == str(
        tmp_path / ".venv-docling/bin/python"
    )


def test_registry_rejects_relative_worker_python_without_base_dir() -> None:
    from pdffast.providers.registry import ProviderConfigurationError, ProviderRegistry

    registry = ProviderRegistry(
        factories={"docling_worker": lambda name, config: config}
    )
    config = _config(
        "docling_local", "docling_worker", runtime=True, benchmark=True
    )
    config["python_executable"] = ".venv-docling/bin/python"

    with pytest.raises(ProviderConfigurationError, match="base_dir"):
        registry.create("docling_local", config)


def test_registry_rejects_missing_required_artifact_before_factory(
    tmp_path: Path,
) -> None:
    from pdffast.providers.registry import ProviderConfigurationError, ProviderRegistry

    factory_called = False

    def factory(name: str, config: dict):
        nonlocal factory_called
        factory_called = True
        return name

    registry = ProviderRegistry(factories={"rapidocr": factory}, base_dir=tmp_path)
    config = _config(
        "rapidocr_ch_light", "rapidocr", runtime=True, benchmark=True
    )
    config["required_artifacts"] = ["missing/model.onnx"]

    with pytest.raises(ProviderConfigurationError, match="required artifact"):
        registry.create("rapidocr_ch_light", config)
    assert factory_called is False


def test_registry_rejects_required_artifact_hash_mismatch_before_factory(
    tmp_path: Path,
) -> None:
    """Catches a present but wrong bundled model passing the offline gate."""
    from pdffast.providers.registry import ProviderConfigurationError, ProviderRegistry

    artifact = tmp_path / "model.onnx"
    artifact.write_bytes(b"wrong-model")
    factory_called = False

    def factory(name: str, config: dict):
        nonlocal factory_called
        factory_called = True
        return name

    registry = ProviderRegistry(factories={"rapidocr": factory}, base_dir=tmp_path)
    config = _config(
        "rapidocr_ch_light", "rapidocr", runtime=True, benchmark=True
    )
    config["required_artifact_sha256"] = {"model.onnx": "0" * 64}

    with pytest.raises(ProviderConfigurationError, match="sha256 mismatch"):
        registry.create("rapidocr_ch_light", config)
    assert factory_called is False


def test_registry_rejects_file_missing_from_required_artifact_manifest(
    tmp_path: Path,
) -> None:
    """Catches an incomplete cache that would otherwise invoke a downloader."""
    from pdffast.providers.registry import ProviderConfigurationError, ProviderRegistry

    model_dir = tmp_path / "model"
    model_dir.mkdir()
    (model_dir / "manifest.json").write_text(
        json.dumps({"files": ["config.json", "model.safetensors"]}),
        encoding="utf-8",
    )
    (model_dir / "config.json").write_text("{}", encoding="utf-8")
    factory_called = False

    def factory(name: str, config: dict):
        nonlocal factory_called
        factory_called = True
        return name

    registry = ProviderRegistry(factories={"marker_worker": factory}, base_dir=tmp_path)
    config = _config(
        "marker_local", "marker_worker", runtime=True, benchmark=False
    )
    config["required_artifact_manifests"] = ["model/manifest.json"]

    with pytest.raises(
        ProviderConfigurationError,
        match="model.safetensors",
    ):
        registry.create("marker_local", config)
    assert factory_called is False


def test_registry_rejects_file_missing_from_required_artifact_tree_before_factory(
    tmp_path: Path,
) -> None:
    """Catches a partial model directory reaching provider initialization."""
    from pdffast.providers.registry import ProviderConfigurationError, ProviderRegistry

    model_dir = tmp_path / "model"
    model_dir.mkdir()
    (model_dir / "config.json").write_text("{}", encoding="utf-8")
    factory_called = False

    def factory(name: str, config: dict):
        nonlocal factory_called
        factory_called = True
        return name

    registry = ProviderRegistry(factories={"paddleocr_text": factory}, base_dir=tmp_path)
    config = _config(
        "paddleocr_v5_mobile", "paddleocr_text", runtime=True, benchmark=True
    )
    config["required_artifact_trees"] = {
        "model": ["config.json", "inference.pdiparams"],
    }

    with pytest.raises(ProviderConfigurationError, match="inference.pdiparams"):
        registry.create("paddleocr_v5_mobile", config)
    assert factory_called is False


def test_registry_wraps_non_object_artifact_manifest_as_configuration_error(
    tmp_path: Path,
) -> None:
    """Catches malformed cache metadata escaping as an implementation TypeError."""
    from pdffast.providers.registry import ProviderConfigurationError, ProviderRegistry

    manifest = tmp_path / "manifest.json"
    manifest.write_text("[]", encoding="utf-8")
    registry = ProviderRegistry(
        factories={"marker_worker": lambda name, config: name},
        base_dir=tmp_path,
    )
    config = _config(
        "marker_local", "marker_worker", runtime=True, benchmark=False
    )
    config["required_artifact_manifests"] = ["manifest.json"]

    with pytest.raises(ProviderConfigurationError, match="invalid.*manifest"):
        registry.create("marker_local", config)


def test_benchmark_disabled_production_provider_still_resolves() -> None:
    from pdffast.providers.registry import ProviderRegistry

    registry = ProviderRegistry(factories={"mineru_worker": _provider})

    provider = registry.create(
        "mineru_local",
        _config("mineru_local", "mineru_worker", runtime=True, benchmark=False),
    )
    assert provider.name == "mineru_local"


def test_runtime_disabled_provider_cannot_resolve() -> None:
    from pdffast.providers.registry import ProviderDisabledError, ProviderRegistry

    registry = ProviderRegistry(
        factories={"marker_worker": lambda name, config: name}
    )

    with pytest.raises(ProviderDisabledError, match="marker_local"):
        registry.create(
            "marker_local",
            _config("marker_local", "marker_worker", runtime=False, benchmark=True),
        )


def test_legacy_enabled_is_not_accepted_as_runtime_authority() -> None:
    from pdffast.providers.registry import ProviderDisabledError, ProviderRegistry

    registry = ProviderRegistry(
        factories={"rapidocr": lambda name, config: name}
    )

    with pytest.raises(ProviderDisabledError, match="runtime_enabled"):
        registry.create(
            "rapidocr_ch_light",
            {"enabled": True, "kind": "rapidocr"},
        )


def test_closure_validation_accepts_runtime_enabled_policy_set() -> None:
    from pdffast.providers.registry import validate_runtime_provider_closure

    configs = {
        "rapidocr_ch_light": _config(
            "rapidocr_ch_light", "rapidocr", runtime=True, benchmark=True
        ),
        "mineru_local": _config(
            "mineru_local", "mineru_worker", runtime=True, benchmark=False
        ),
    }

    assert validate_runtime_provider_closure(
        _policy("rapidocr_ch_light", "mineru_local"), configs
    ) == frozenset({"rapidocr_ch_light", "mineru_local"})


def test_closure_validation_rejects_missing_provider() -> None:
    from pdffast.providers.registry import (
        ProviderClosureError,
        validate_runtime_provider_closure,
    )

    with pytest.raises(ProviderClosureError, match="mineru_local.*missing"):
        validate_runtime_provider_closure(
            _policy("rapidocr_ch_light", "mineru_local"),
            {
                "rapidocr_ch_light": _config(
                    "rapidocr_ch_light", "rapidocr", runtime=True, benchmark=True
                )
            },
        )


def test_closure_validation_rejects_runtime_disabled_provider() -> None:
    from pdffast.providers.registry import (
        ProviderClosureError,
        validate_runtime_provider_closure,
    )

    with pytest.raises(ProviderClosureError, match="marker_local.*runtime-disabled"):
        validate_runtime_provider_closure(
            _policy("marker_local"),
            {
                "marker_local": _config(
                    "marker_local", "marker_worker", runtime=False, benchmark=True
                )
            },
        )


def test_closure_validation_rejects_nonproduction_adapter_kind() -> None:
    from pdffast.providers.registry import (
        ProviderClosureError,
        validate_runtime_provider_closure,
    )

    with pytest.raises(ProviderClosureError, match="pp_structure_v3_light.*unsupported"):
        validate_runtime_provider_closure(
            _policy("pp_structure_v3_light"),
            {
                "pp_structure_v3_light": _config(
                    "pp_structure_v3_light",
                    "pp_structure_v3",
                    runtime=True,
                    benchmark=True,
                )
            },
        )


def test_registry_resolves_configured_alias_of_builtin_kind():
    from pdffast.providers.registry import ProviderRegistry, validate_runtime_provider_closure

    config = _config("mobile_alias", "paddleocr_text", runtime=True, benchmark=False)
    registry = ProviderRegistry(factories={"paddleocr_text": _provider})
    configs = {"mobile_alias": config}

    assert validate_runtime_provider_closure(
        _policy("mobile_alias"), configs, registry=registry
    ) == {"mobile_alias"}
    assert registry.create("mobile_alias", config).name == "mobile_alias"


def test_layout_capability_uses_registered_normalizer_binding():
    from pdffast.fallback.router import output_contract_for_route
    from pdffast.providers.runtime.registry import (
        ProviderClosureError, ProviderRegistry, validate_runtime_provider_closure,
    )

    name = "custom_layout"
    route = "PAGE_DOCUMENT_LAYOUT_PARSE"
    policy = _policy(name)
    policy["tasks"][0].update(capability_route=route, output_contract=output_contract_for_route(route))
    config = {name: {"kind": "rapidocr", "runtime_enabled": True}}
    with pytest.raises(ProviderClosureError, match="cannot emit"):
        validate_runtime_provider_closure(policy, config, registry=ProviderRegistry())

    custom = ProviderRegistry(plugins={name: {
        "kind": "rapidocr",
        "factory": "example.adapter:Provider",
        "normalizer": "example.layout:normalize",
    }})
    assert validate_runtime_provider_closure(policy, config, registry=custom) == {name}
