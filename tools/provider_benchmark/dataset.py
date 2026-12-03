"""评测输入、预测和运行记录使用的公共文件契约。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

ASSET_TYPES = ("image", "pdf")
CANONICAL_CHANNELS = ("tables", "formulas", "reading_blocks", "spatial_text", "relations")


def read_jsonl(path: Path) -> list[dict]:
    rows = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict):
            raise ValueError(f"{path}:{number}: expected JSON object")
        rows.append(row)
    return rows


def expected_fingerprint(rows: list[dict]) -> str:
    return hashlib.sha256(
        json.dumps(rows, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def asset_path(base_dir: Path, value: object) -> Path | None:
    if not isinstance(value, str) or not value:
        return None
    path = Path(value).expanduser()
    return (base_dir / path).resolve()


def file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def snapshot_assets(rows: list[dict], base_dir: Path) -> dict[str, dict[str, str]]:
    snapshot = {}
    for row in rows:
        digests = {}
        for kind in ASSET_TYPES:
            path = asset_path(base_dir, row.get(kind))
            if path is not None and path.is_file():
                digest = file_sha256(path)
                if row.get(f"input_{kind}_sha256") not in (None, digest):
                    raise ValueError(f"asset fingerprint mismatch: {row['page_id']}/{kind}")
                digests[kind] = digest
        if digests:
            snapshot[row["page_id"]] = digests
    return snapshot


def read_run_manifest(predictions: Path, fingerprint: str | None) -> dict:
    path = predictions.parent / "run_manifest.json"
    meta = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    recorded = meta.get("dataset_fingerprint_sha256")
    if recorded and fingerprint is None:
        raise ValueError(f"mapping has no dataset fingerprint; rerun prepare-gt: {predictions}")
    if recorded and recorded != fingerprint:
        raise ValueError(f"dataset fingerprint mismatch: {predictions}")
    return meta


def verify_assets(expected: dict, actual: dict, source: Path) -> None:
    for page_id, digests in expected.items():
        for kind, digest in digests.items():
            if digest != actual.get(page_id, {}).get(kind):
                raise ValueError(f"asset fingerprint mismatch: {page_id}/{kind} in {source}")


def create_output_dir(path: Path) -> None:
    try:
        path.mkdir(parents=True)
    except FileExistsError as exc:
        raise ValueError(f"output is not empty or already exists: {path}; choose a new directory") from exc
