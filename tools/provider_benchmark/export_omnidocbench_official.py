"""Prepare selected OmniDocBench official GT and per-Provider Markdown for official end2end evaluation.

No OCR inference and no hand-crafted CER/accuracy. Keeps official annotation objects
unchanged, preserving ignore/order/relation/table HTML/formula LaTeX metadata.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from .dataset import create_output_dir, expected_fingerprint, read_jsonl
from .omnidocbench_official import load_official_predictions, write_official_predictions


def render_eval_config(*, gt: Path, predictions: Path) -> str:
    """Return config for official end2end evaluator, excluding CDM/TeX dependency."""
    gt_value, pred_value = json.dumps(str(gt)), json.dumps(str(predictions))
    return (
        "end2end_eval:\n"
        "  metrics:\n"
        "    text_block:\n"
        "      metric: [Edit_dist]\n"
        "    display_formula:\n"
        "      metric: [Edit_dist]\n"
        "    table:\n"
        "      metric: [TEDS, Edit_dist]\n"
        "      teds_workers: 2\n"
        "    reading_order:\n"
        "      metric: [Edit_dist]\n"
        "  dataset:\n"
        "    dataset_name: end2end_dataset\n"
        "    ground_truth:\n"
        f"      data_path: {gt_value}\n"
        "    prediction:\n"
        f"      data_path: {pred_value}\n"
        "    match_method: quick_match\n"
        "    match_workers: 2\n"
    )


def export_official_evaluation(
    *, annotations: Path, manifest: Path, output_dir: Path,
    prediction_files: list[Path] | None = None,
    exclude: list[str] | None = None,
) -> dict[str, Any]:
    annotations = annotations.resolve()
    manifest = manifest.resolve()
    output_dir = output_dir.resolve()
    raw_gt = annotations.read_bytes()
    annotated_pages = json.loads(raw_gt)
    if not isinstance(annotated_pages, list):
        raise ValueError("official annotations must be a JSON list")
    rows = read_jsonl(manifest)
    if not rows:
        raise ValueError("empty benchmark manifest")
    ids = [row.get("page_id") for row in rows]
    if any(not isinstance(i, str) or not i for i in ids) or len(set(ids)) != len(ids):
        raise ValueError("duplicate or invalid page_id")
    fingerprint = expected_fingerprint(rows)

    selection_file = manifest.parent / "selection.json"
    selection = json.loads(selection_file.read_text(encoding="utf-8")) if selection_file.exists() else {}
    annotations_sha = hashlib.sha256(raw_gt).hexdigest()
    if selection.get("official_annotations_sha256") and selection["official_annotations_sha256"] != annotations_sha:
        raise ValueError("official annotation fingerprint differs from selection.json")

    subset, page_map = [], {}
    filenames = set()
    for row in rows:
        index = row.get("source_annotation_index")
        if not isinstance(index, int) or isinstance(index, bool) or index < 0 or index >= len(annotated_pages):
            raise ValueError(f"invalid source_annotation_index for {row.get('page_id')}")
        page_id = f"omnidocbench_{index:05d}"
        if row["page_id"] != page_id:
            raise ValueError(f"manifest page_id/index mismatch: {row['page_id']} != {page_id}")
        page = annotated_pages[index]
        if not isinstance(page, dict):
            raise ValueError(f"official annotation {index} is not a JSON object")
        info = page.get("page_info") or {}
        image_name = Path(str(info.get("image_path") or "")).name
        if not image_name or row.get("source_image_name") != image_name:
            raise ValueError(f"official image name mismatch for {page_id}")
        if Path(image_name).suffix.lower() not in (".png", ".jpg"):
            raise ValueError(f"unsupported official image extension: {image_name}")
        md_filename = Path(image_name).stem + ".md"
        if md_filename in filenames:
            raise ValueError(f"duplicate official MD filename {md_filename}")
        filenames.add(md_filename)
        page_map[page_id] = md_filename
        subset.append(page)  # 保留官方标注中的布局、顺序和关系。

    excluded = set(exclude or [])
    predictions = load_official_predictions(
        page_map=page_map, prediction_files=prediction_files or [],
        fingerprint=fingerprint, exclude=excluded,
    )
    gt_file = output_dir / "OmniDocBench.selected.json"
    create_output_dir(output_dir)
    gt_file.write_text(json.dumps(subset, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    results = []
    details = write_official_predictions(
        page_map=page_map, predictions=predictions, out=output_dir / "predictions",
    )
    for provider, detail in details.items():
        directory = Path(detail["path"])
        config_path = output_dir / "configs" / f"{provider}.yaml"
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(
            render_eval_config(gt=gt_file, predictions=directory), encoding="utf-8"
        )
        results.append({
            "provider": provider, "status_counts": detail["statuses"],
            "prediction_dir": str(directory), "config": str(config_path),
            "empty_or_failed_predictions": detail["markdown_files"] - detail["nonempty_markdown_files"],
        })
    output = {
        "source_annotations": str(annotations),
        "source_sha256": annotations_sha,
        "manifest": str(manifest),
        "dataset_fingerprint_sha256": fingerprint,
        "selected_pages": len(rows),
        "official_gt": str(gt_file),
        "providers": results,
        "excluded_providers": sorted(excluded),
        "scoring": "NOT_RUN_OFFICIAL_EVALUATOR_REQUIRED",
        "warning": "Raster-only PDF inputs are not native-layer PDF classification tests. "
                   "Predictions contain plain canonical text; unsupported structured capabilities "
                   "must be marked N/A instead of interpreted as valid table/layout scores.",
    }
    (output_dir / "export_manifest.json").write_text(
        json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description="Export subset official GT and Provider predictions")
    parser.add_argument("--annotations", required=True, type=Path)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--predictions", nargs="*", type=Path, default=[])
    parser.add_argument("--exclude", nargs="*", default=[])
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    out = export_official_evaluation(
        annotations=args.annotations, manifest=args.manifest,
        prediction_files=args.predictions, output_dir=args.out, exclude=args.exclude
    )
    print(json.dumps({
        "selected_pages": out["selected_pages"],
        "gt_file": out["official_gt"],
        "providers_exported": [p["provider"] for p in out["providers"]],
        "scoring": out["scoring"],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
