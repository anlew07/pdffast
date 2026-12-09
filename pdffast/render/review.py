"""从已保存的规范文档生成 Markdown 与渲染清单。"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from .document import VERSION
from .llm_ready import build_rendered_document, validate_canonical


def load_json(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"JSON 顶层必须是对象：{path}")
    return data


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="从规范文档生成面向 LLM 的 Markdown")
    ap.add_argument("--canonical", required=True, help="规范文档 canonical_document.json")
    ap.add_argument("--output", required=True, help="output directory")
    ap.add_argument("--validate-only", action="store_true", help="validate and render in-memory only; do not write final files")
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    canonical_path = Path(args.canonical)
    output_dir = Path(args.output)

    doc = load_json(canonical_path)
    validate_canonical(doc)
    markdown, manifest = build_rendered_document(doc)

    print("=" * 120)
    print(f"Markdown 文档渲染 | version={VERSION} | source={doc.get('source_file')}")
    print("=" * 120)
    s = manifest["summary"]
    print(f"Sections            | {s['section_count']}")
    print(f"Canonical records   | {s['canonical_record_count']}")
    print(f"Accounted records   | {s['record_disposition_count']}/{s['canonical_record_count']}")
    print(f"Rendered records    | {s['rendered_record_count']}")
    print(f"Paragraphs          | {s['paragraph_rendered_count']}")
    print(f"Tables              | {s['table_rendered_count']}")
    print(f"PAGE fallback       | {s['page_fallback_rendered_count']}")
    print(f"  OCR               | {s['page_ocr_fallback_rendered_count']}")
    print(f"  Layout            | {s['page_layout_fallback_rendered_count']}")
    print(f"PAGE source dedup   | {s['page_fallback_duplicate_source_suppressed_count']}")
    print(f"REGION enrichment   | {s['region_text_enrichment_rendered_count']}")
    print(f"REGION image        | {s['region_confirmed_image_rendered_count']}")
    print(f"REGION unresolved   | {s['region_unresolved_placeholder_count']}")
    print(f"REGION detached     | {s['detached_region_rendered_count']}")
    print(f"Preserved visuals   | {s['preserved_visual_placeholder_count']}")
    print(f"INLINE replacement  | {s['inline_replacement_count']}")
    print(f"INLINE supplement   | {s['inline_partial_supplement_count']}")
    print(f"INLINE accounted    | {s['inline_overlay_accounted_count']}")
    print(f"Suppressed duplicate| {s['suppressed_duplicate_count']}")
    print(f"Markdown chars      | {s['markdown_char_count']}")
    print(f"Ground truth        | NOT USED")
    print(f"Validation          | {'PASS' if manifest['validation']['pass'] else 'FAIL'}")

    if manifest["validation"]["errors"]:
        for err in manifest["validation"]["errors"]:
            print(f"  ERROR              | {err}")

    if args.validate_only:
        print("Write final         | NO")
        print("Next                | rerun without --validate-only")
        print("=" * 120)
        return 0 if manifest["validation"]["pass"] else 2

    if not manifest["validation"]["pass"]:
        print("Write final         | NO (validation failed)")
        print("=" * 120)
        return 2

    output_dir.mkdir(parents=True, exist_ok=True)
    md_path = output_dir / "llm_ready.md"
    manifest_path = output_dir / "render_manifest.json"
    md_path.write_text(markdown, encoding="utf-8")

    manifest["inputs"] = {
        "canonical_document": str(canonical_path),
        "canonical_sha256": sha256_file(canonical_path),
    }
    manifest["outputs"] = {
        "llm_ready_markdown": str(md_path),
        "render_manifest": str(manifest_path),
    }
    write_json(manifest_path, manifest)

    print(f"Markdown            | {md_path}")
    print(f"Manifest            | {manifest_path}")
    print("Write final         | YES")
    print("=" * 120)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
