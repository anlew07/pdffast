"""规范预测的兼容读取入口，复用按输出格式组织的转换器。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from .normalizers.common import (
    AVAILABILITY_VALUES as AVAILABILITY_VALUES,
    SCHEMA_VERSION as SCHEMA_VERSION,
    STATUS_MAP as STATUS_MAP,
    VERSION as VERSION,
    availability as availability,
    load_json as load_json,
    selected_task_map as selected_task_map,
    sha256_file as sha256_file,
    source_sha256 as source_sha256,
    text_payload as text_payload,
    validate_canonical as validate_canonical,
    validate_task_result as validate_task_result,
)
from .normalizers.docling import (
    extract_docling_reading_blocks as extract_docling_reading_blocks,
    normalize_docling as normalize_docling,
)
from .normalizers.markdown import (
    extract_formulas as extract_formulas,
    extract_reading_blocks as extract_reading_blocks,
    extract_tables as extract_tables,
    markdown_to_plain_text as markdown_to_plain_text,
    parse_html_table as parse_html_table,
    strip_html as strip_html,
    table_plain_text as table_plain_text,
)
from .normalizers.marker import normalize_marker as normalize_marker
from .normalizers.mineru import normalize_mineru as normalize_mineru
from .normalizers.ocr_geometry import _machine_code_safety_diagnostics as _machine_code_safety_diagnostics
from .normalizers.paddle_layout import (
    extract_ppstructure_reading_blocks as extract_ppstructure_reading_blocks,
    normalize_paddleocr_vl_16 as normalize_paddleocr_vl_16,
    normalize_pp_structure_v3 as normalize_pp_structure_v3,
)
from .normalizers.paddle_text import normalize_paddleocr_v5_mobile as normalize_paddleocr_v5_mobile
from .normalizers.rapidocr import normalize_rapidocr as normalize_rapidocr
from .normalizers.supplemental import SupplementalEvidence
from .runtime.registry import DEFAULT_NORMALIZER_PATHS, ProviderNormalizer, load_normalizer


# 历史原始结果的 kind 字段可能缺失。这组标识只用于旧版产物回放。
_LEGACY_NORMALIZERS: dict[str, ProviderNormalizer] = {
    "rapidocr_ch_light": normalize_rapidocr,
    "mineru_local": normalize_mineru,
    "marker_local": normalize_marker,
    "docling_local": normalize_docling,
    "pp_structure_v3_light": normalize_pp_structure_v3,
    "paddleocr_v5_mobile": normalize_paddleocr_v5_mobile,
    "paddleocr_vl_16": normalize_paddleocr_vl_16,
}
SUPPORTED_PROVIDERS = set(_LEGACY_NORMALIZERS)


def validate_manifest(
    manifest: dict[str, Any],
    provider: str,
) -> dict[str, dict[str, Any]]:
    if manifest.get("name") != "provider_benchmark":
        raise ValueError(
            "not a provider_benchmark manifest: "
            f"name={manifest.get('name')!r}"
        )

    task_map = selected_task_map(manifest)

    selected_task_count = manifest.get("selected_task_count")
    if selected_task_count != len(task_map):
        raise ValueError(
            "selected_task_count mismatch: "
            f"manifest={selected_task_count}, actual={len(task_map)}"
        )

    selection = manifest.get("selection") or {}
    requested = selection.get("requested_providers") or []

    if provider not in requested:
        raise ValueError(
            f"provider {provider!r} is not in "
            f"manifest requested_providers={requested}"
        )

    if provider not in SUPPORTED_PROVIDERS:
        raise ValueError(
            f"unsupported adapter {provider!r}; "
            f"supported={sorted(SUPPORTED_PROVIDERS)}"
        )

    return task_map


def _offline_normalizer(
    result: dict[str, Any],
    provider: str,
    plugin_normalizer_paths: Mapping[str, str] | None,
) -> ProviderNormalizer:
    plugin_path = (plugin_normalizer_paths or {}).get(provider)
    if plugin_path is not None:
        return load_normalizer(plugin_path)
    legacy = _LEGACY_NORMALIZERS.get(provider)
    if legacy is not None:
        return legacy
    kind = result["provider"].get("kind")
    entrypoint = DEFAULT_NORMALIZER_PATHS.get(kind) if isinstance(kind, str) else None
    if entrypoint is not None:
        return load_normalizer(entrypoint)
    raise ValueError(f"no adapter for provider={provider}")


def normalize_one(
    manifest: dict[str, Any],
    manifest_path: Path,
    task_map: dict[str, dict[str, Any]],
    provider: str,
    result_path: Path,
    *,
    result_data: dict[str, Any] | None = None,
    known_hashes: Mapping[str, str] | None = None,
    plugin_normalizer_paths: Mapping[str, str] | None = None,
    normalizer: ProviderNormalizer | None = None,
) -> dict[str, Any]:
    result = result_data if result_data is not None else load_json(result_path)
    manifest_task = validate_task_result(result, task_map, provider)
    if normalizer is None:
        normalizer = _offline_normalizer(result, provider, plugin_normalizer_paths)
    prediction = normalizer(
        result=result,
        manifest_task=manifest_task,
        manifest_path=manifest_path,
        result_path=result_path,
        known_hashes=known_hashes,
    )
    if result.get("supplemental_evidence") is not None:
        prediction["supplemental_evidence"] = SupplementalEvidence.from_dict(
            result["supplemental_evidence"]
        ).to_dict()
    validate_canonical(prediction)
    return prediction


def normalize_prediction(
    *,
    manifest: dict[str, Any],
    manifest_path: Path,
    task_map: dict[str, dict[str, Any]],
    provider: str,
    result_path: Path,
    result_data: dict[str, Any] | None = None,
    known_hashes: Mapping[str, str] | None = None,
    plugin_normalizer_paths: Mapping[str, str] | None = None,
    normalizer: ProviderNormalizer | None = None,
) -> dict[str, Any]:
    """将一条已批准的服务商原始结果规范化为 CanonicalPrediction。"""
    return normalize_one(
        manifest=manifest,
        manifest_path=Path(manifest_path),
        task_map=task_map,
        provider=provider,
        result_path=Path(result_path),
        result_data=result_data,
        known_hashes=known_hashes,
        plugin_normalizer_paths=plugin_normalizer_paths,
        normalizer=normalizer,
    )
