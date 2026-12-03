import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest


APPROVED_KINDS = {
    "rapidocr",
    "paddleocr_text",
    "paddleocr_vl",
    "docling_worker",
    "mineru_worker",
    "marker_worker",
}


def test_provider_runtime_value_types_have_stable_fields() -> None:
    from pdffast.providers.base import (
        ProviderPreflight,
        ProviderTask,
        RawProviderResult,
    )

    task = ProviderTask(
        task_id="task-1",
        capability_route="REGION_MULTIMODAL_PARSE",
        input_image=Path("input.png"),
        metadata={"page_number": 1},
    )
    preflight = ProviderPreflight(
        provider="rapidocr_ch_light",
        available=True,
        detail="ready",
        metadata={"version": "test"},
    )
    result = RawProviderResult(
        provider="rapidocr_ch_light",
        task_id="task-1",
        status="SUCCEEDED",
        payload={"text": "ok"},
        markdown="ok",
        elapsed_seconds=0.1,
        warnings=("fixture",),
    )

    assert task.input_image == Path("input.png")
    assert preflight.available is True
    assert result.warnings == ("fixture",)


def test_registry_declares_only_approved_lazy_adapter_kinds() -> None:
    from pdffast.providers.registry import DEFAULT_ADAPTER_PATHS

    assert set(DEFAULT_ADAPTER_PATHS) == APPROVED_KINDS

    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import json, sys; "
                "import pdffast.providers.registry; "
                "print(json.dumps(sorted(name for name in "
                "['rapidocr', 'paddleocr', 'docling', 'mineru', 'marker'] "
                "if name in sys.modules)))"
            ),
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    assert json.loads(probe.stdout) == []


def test_registry_creates_injected_provider_without_optional_imports() -> None:
    from pdffast.providers.registry import ProviderRegistry

    def factory(name, config):
        return SimpleNamespace(
            name=name,
            config=config,
            preflight=lambda: None,
            initialize=lambda: None,
            execute=lambda task: None,
            close=lambda: None,
        )

    registry = ProviderRegistry(factories={"rapidocr": factory})
    config = {
        "runtime_enabled": True,
        "benchmark_enabled": True,
        "kind": "rapidocr",
        "params": {"lang": "ch"},
    }
    provider = registry.create("rapidocr_ch_light", config)
    assert provider.name == "rapidocr_ch_light"
    assert provider.config == config


@pytest.mark.parametrize("field", ["name", "preflight", "initialize", "execute", "close"])
def test_registry_rejects_malformed_factory_result(field) -> None:
    from pdffast.providers.registry import ProviderConfigurationError, ProviderRegistry

    def factory(name, config):
        provider = SimpleNamespace(
            name=name,
            preflight=lambda: None,
            initialize=lambda: None,
            execute=lambda task: None,
            close=lambda: None,
        )
        setattr(provider, field, "bad")
        return provider

    registry = ProviderRegistry(factories={"rapidocr": factory})

    with pytest.raises(ProviderConfigurationError, match=field):
        registry.create(
            "rapidocr_ch_light", {"runtime_enabled": True, "kind": "rapidocr"}
        )


def test_registry_rejects_disabled_provider() -> None:
    from pdffast.providers.registry import ProviderDisabledError, ProviderRegistry

    with pytest.raises(ProviderDisabledError, match="marker_local"):
        ProviderRegistry(factories={}).create(
            "marker_local",
            {
                "runtime_enabled": False,
                "benchmark_enabled": True,
                "kind": "marker_worker",
            },
        )


def test_registry_rejects_unknown_adapter_kind() -> None:
    from pdffast.providers.registry import ProviderRegistry, UnknownProviderKindError

    with pytest.raises(UnknownProviderKindError, match="generic_cli"):
        ProviderRegistry(factories={}).create(
            "rapidocr_ch_light",
            {
                "runtime_enabled": True,
                "benchmark_enabled": False,
                "kind": "generic_cli",
            },
        )
