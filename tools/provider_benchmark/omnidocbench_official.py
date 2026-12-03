"""Lossless 60-page OmniDocBench GT subset and official Markdown prediction export.

Official annotations are preserved, not converted into guessed page text.
Use the OmniDocBench official evaluator for text, table, formula and order scores.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import Counter
from pathlib import Path

from .dataset import create_output_dir, expected_fingerprint, read_jsonl, read_run_manifest

SUCCESS = {"SUCCESS", "SUCCESS_WITH_WARNINGS"}
PROVIDER = re.compile(r"[A-Za-z0-9_.-]+")


def prepare_gt(*, manifest: Path, annotations: Path, out: Path) -> dict:
    manifest, annotations, out = manifest.resolve(), annotations.resolve(), out.resolve()
    rows = read_jsonl(manifest)
    if not rows:
        raise ValueError("empty benchmark manifest")
    raw = annotations.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    selection_file = manifest.parent / "selection.json"
    if not selection_file.is_file():
        raise ValueError(f"missing selection.json: {selection_file}")
    selection = json.loads(selection_file.read_text(encoding="utf-8"))
    if selection.get("official_annotations_sha256") != digest:
        raise ValueError("official annotation SHA256 mismatch")
    source = json.loads(raw)
    if not isinstance(source, list):
        raise ValueError("expected official GT JSON array")
    seen_indices, seen_ids, seen_filenames = set(), set(), set()
    subset, mapping = [], []
    for row in rows:
        pid, index, image = row.get("page_id"), row.get("source_annotation_index"), row.get("source_image_name")
        if not isinstance(pid, str) or not pid or pid in seen_ids:
            raise ValueError(f"invalid/duplicate page_id: {pid!r}")
        if isinstance(index, bool) or not isinstance(index, int) or index < 0 or index >= len(source) or index in seen_indices:
            raise ValueError(f"invalid/duplicate official annotation index: {index!r}")
        info = source[index].get("page_info") or {}
        official_image = Path(info.get("image_path") or "").name
        if not isinstance(image, str) or image != official_image or Path(image).name != image:
            raise ValueError(f"source image mismatch at index {index}: {image!r} / {official_image!r}")
        if Path(image).suffix.lower() not in {".png", ".jpg"}:
            raise ValueError(f"unsupported official image filename: {image}")
        filename = image[:-4] + ".md"
        if filename in seen_filenames:
            raise ValueError(f"duplicate official Markdown filename: {filename}")
        seen_ids.add(pid)
        seen_indices.add(index)
        seen_filenames.add(filename)
        subset.append(source[index])  # 原样保留布局、忽略项、顺序和关系等字段。
        mapping.append({
            "page_id": pid, "source_annotation_index": index,
            "source_image_name": image, "markdown_filename": filename,
            "benchmark_stratum": row.get("benchmark_stratum"),
        })
    create_output_dir(out)
    (out / "official_gt_subset.json").write_text(
        json.dumps(subset, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (out / "mapping.jsonl").write_text(
        "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in mapping),
        encoding="utf-8",
    )
    result = {
        "pages": len(mapping),
        "by_stratum": dict(Counter(row["benchmark_stratum"] for row in mapping)),
        "annotation_sha256": digest,
        "dataset_fingerprint_sha256": expected_fingerprint(rows),
        "quality": "NOT_SCORED_USE_OFFICIAL_EVALUATOR",
        "gt_path": str(out / "official_gt_subset.json"),
        "mapping_path": str(out / "mapping.jsonl"),
    }
    (out / "export_summary.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return result


def load_official_predictions(
    *, page_map: dict[str, str], prediction_files: list[Path],
    fingerprint: str | None, exclude: set[str] | None = None,
) -> dict[str, dict[str, dict]]:
    """在写任何导出文件之前，验证清单和每条预测的归属。"""
    providers: dict[str, dict[str, dict]] = {}
    for path in prediction_files:
        path = path.resolve()
        read_run_manifest(path, fingerprint)
        for row in read_jsonl(path):
            pid = row.get("page_id")
            if pid == "__teardown__":
                continue
            provider = row.get("provider")
            if not isinstance(provider, str) or provider in {".", ".."} or not PROVIDER.fullmatch(provider):
                raise ValueError(f"invalid provider: {provider!r}")
            if exclude is not None and provider in exclude:
                continue
            if not isinstance(pid, str) or pid not in page_map:
                raise ValueError(f"unrecognized prediction page_id: {pid!r}")
            predictions = providers.setdefault(provider, {})
            if pid in predictions:
                raise ValueError(f"duplicate prediction: {(pid, provider)}")
            predictions[pid] = row
    return providers


def write_official_predictions(
    *, page_map: dict[str, str], predictions: dict[str, dict[str, dict]], out: Path,
) -> dict:
    """每个 Provider 为所有选中页写一份 Markdown，缺失和失败页为空文件。"""
    details = {}
    for provider, rows in sorted(predictions.items()):
        provider_dir = out / provider
        provider_dir.mkdir(parents=True)
        counts = Counter()
        nonempty = 0
        for pid, filename in page_map.items():
            row = rows.get(pid, {})
            status = str(row.get("status") or "MISSING")
            counts[status] += 1
            text = row.get("text") if status in SUCCESS else ""
            if not isinstance(text, str) or not text.strip():
                text = ""
            nonempty += bool(text)
            (provider_dir / filename).write_text(text, encoding="utf-8")
        details[provider] = {
            "statuses": dict(counts),
            "path": str(provider_dir),
            "markdown_files": len(page_map),
            "nonempty_markdown_files": nonempty,
        }
    return details


def export_predictions(*, mapping_path: Path, prediction_files: list[Path], out: Path) -> dict:
    mapping_path = mapping_path.resolve()
    mapping = read_jsonl(mapping_path)
    if not mapping:
        raise ValueError("empty official mapping")
    page_map = {}
    names = set()
    for item in mapping:
        pid, name = item.get("page_id"), item.get("markdown_filename")
        if not isinstance(pid, str) or not pid or pid in page_map:
            raise ValueError("duplicate/invalid page_id in mapping")
        if not isinstance(name, str) or not name.endswith(".md") or Path(name).name != name or name in names:
            raise ValueError("duplicate/invalid markdown filename in mapping")
        page_map[pid] = name
        names.add(name)
    summary_path = mapping_path.parent / "export_summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.is_file() else {}
    predictions = load_official_predictions(
        page_map=page_map, prediction_files=prediction_files,
        fingerprint=summary.get("dataset_fingerprint_sha256"),
    )
    if not predictions:
        raise ValueError("no Provider predictions")
    out = out.resolve()
    create_output_dir(out)
    details = write_official_predictions(page_map=page_map, predictions=predictions, out=out)
    result = {
        "expected_pages": len(page_map), "providers": details,
        "note": "Missing and failed predictions are exported as empty Markdown files.",
    }
    (out / "prediction_export_summary.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="OmniDocBench official evaluation data bridge")
    sub = parser.add_subparsers(dest="command", required=True)
    pgt = sub.add_parser("prepare-gt")
    pgt.add_argument("--manifest", required=True, type=Path)
    pgt.add_argument("--annotations", required=True, type=Path)
    pgt.add_argument("--out", required=True, type=Path)
    pp = sub.add_parser("export-predictions")
    pp.add_argument("--mapping", required=True, type=Path)
    pp.add_argument("--predictions", required=True, nargs="+", type=Path)
    pp.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    value = (
        prepare_gt(manifest=args.manifest, annotations=args.annotations, out=args.out)
        if args.command == "prepare-gt" else
        export_predictions(mapping_path=args.mapping, prediction_files=args.predictions, out=args.out)
    )
    print(json.dumps(value, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
