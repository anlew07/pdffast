from hashlib import sha256
import json
from pathlib import Path

import pytest

from pdffast.providers.normalization import normalize_prediction


PROVIDERS = (
    ("rapidocr_ch_light", "rapidocr"),
    ("paddleocr_v5_mobile", "paddleocr_text"),
    ("paddleocr_vl_16", "paddleocr_vl"),
    ("pp_structure_v3_light", "pp_structure_v3"),
    ("docling_local", "docling_worker"),
    ("mineru_local", "mineru_worker"),
    ("marker_local", "marker_worker"),
)


pytestmark = pytest.mark.migration

@pytest.mark.parametrize(("provider", "kind"), PROVIDERS)
def test_prediction_normalizer_is_byte_identical(
    tmp_path: Path,
    provider: str,
    kind: str,
    monkeypatch: pytest.MonkeyPatch,
    migration_baseline: dict,
) -> None:
    # Paths and the input files' byte digests are part of the normalized output.
    monkeypatch.chdir(tmp_path)
    manifest_path = Path("provider_manifest.json")
    result_path = Path(f"{provider}_result.json")
    task = {
        "task_id": "synthetic-region-1",
        "task_type": "REGION_FALLBACK",
        "page_number": 1,
        "source_id": "region-1",
        "capability_route": "REGION_MULTIMODAL_PARSE",
        "input_image": "region.png",
    }
    manifest = {
        "name": "provider_benchmark",
        "selected_task_count": 1,
        "selected_tasks": [task],
        "selection": {"requested_providers": [provider]},
    }
    result = {
        **task,
        "provider": {
            "name": provider,
            "kind": kind,
            "model_or_engine": "synthetic-engine",
        },
        "status": "SUCCESS",
        "elapsed_seconds": 0.125,
        "text": "合成 Provider 文本 123",
        "confidence": 0.98,
        "warnings": [],
        "quality_hints": {"empty": False, "char_count": 12},
        "structure": {},
        "provider_raw_refs": [],
    }
    manifest_path.write_bytes(json.dumps(manifest, ensure_ascii=False, indent=2).encode())
    result_path.write_bytes(json.dumps(result, ensure_ascii=False, indent=2).encode())
    task_map = {task["task_id"]: task}

    candidate = normalize_prediction(
        manifest=manifest,
        manifest_path=manifest_path,
        task_map=task_map,
        provider=provider,
        result_path=result_path,
    )
    serialized = json.dumps(candidate, ensure_ascii=False, indent=2).encode()
    assert sha256(serialized).hexdigest() == migration_baseline["prediction_sha256"][provider]
