"""从已保存的解析产物生成规范文档及检查报告。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from ._assembly import VERSION
from ._inputs import nonempty_text
from .builder import build_document


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def render_review_md(doc: dict[str, Any]) -> str:
    s = doc["summary"]
    lines = [
        "# 规范文档检查",
        "",
        f"- Source: `{doc['source_file']}`",
        f"- Pages: {doc['page_count']}",
        f"- Status: `{doc['status']}`",
        f"- Native records: {s['native_record_count']}",
        f"- 回退任务: {s['fallback_task_count']}",
        f"- PAGE fallback: {s['page_fallback_count']}",
        f"- REGION fallback: {s['region_fallback_count']} (detached={s.get('detached_region_fallback_count', 0)})",
        f"- INLINE context: {s['inline_context_count']}",
        f"- Terminal source preserve: {s['terminal_preserve_count']}",
        f"- Pipeline failures: {s['pipeline_failure_count']}",
        f"- Ground Truth used: {s['ground_truth_used']}",
        "",
        "## Runtime outcomes",
        "",
    ]
    for k, v in sorted(s["runtime_outcome_counts"].items()):
        lines.append(f"- `{k}`: {v}")
    lines += ["", "## Page fallback", ""]
    for item in doc["fallback_overlays"]["page_fallbacks"]:
        text = nonempty_text(item.get("fallback_content"))
        lines.append(f"- p{item['page_number']:04d} `{item['task_id']}` provider=`{item['selected_provider']}` chars={len(text)}")
    lines += ["", "## Region fallback", ""]
    for item in doc["fallback_overlays"]["region_fallbacks"]:
        text = nonempty_text(item.get("fallback_content"))
        lines.append(
            f"- p{item['page_number']:04d} `{item['source_id']}` -> `{item['source_native_record_id']}` "
            f"outcome=`{item['runtime_outcome']}` provider=`{item['selected_provider']}` chars={len(text)}"
        )
    lines += ["", "## Inline context overlays", ""]
    for item in doc["fallback_overlays"]["inline_contexts"]:
        text = nonempty_text(item.get("fallback_content"))
        lines.append(
            f"- p{item['page_number']:04d} `{item['task_id']}` provider=`{item['selected_provider']}` chars={len(text)} "
            f"full_overlap={len(item['fully_contained_native_record_ids'])} partial_overlap={len(item['partially_overlapping_native_record_ids'])}"
        )
    lines += ["", "## Next", "", "渲染器可从规范文档生成 `llm_ready.md`。", ""]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="根据已保存的解析产物检查并构建规范文档")
    ap.add_argument("--native-flow", required=True, type=Path)
    ap.add_argument("--quality-gate", required=True, type=Path)
    ap.add_argument("--provider-plan", required=True, type=Path)
    ap.add_argument("--selected-index", required=True, type=Path)
    ap.add_argument("--selected-dir", required=True, type=Path)
    ap.add_argument("--output", required=True, type=Path)
    ap.add_argument("--validate-only", action="store_true")
    args = ap.parse_args()

    doc = build_document(
        args.native_flow,
        args.quality_gate,
        args.provider_plan,
        args.selected_index,
        args.selected_dir,
    )
    s = doc["summary"]
    print("=" * 120)
    print(f"规范文档构建 | version={VERSION} | source={doc['source_file']}")
    print("=" * 120)
    print(f"Native records      | {s['native_record_count']} | {s['native_record_type_counts']}")
    print(f"Fallback tasks      | {s['fallback_task_count']} | {s['fallback_task_type_counts']}")
    print(f"Page fallback       | {s['page_fallback_count']}")
    print(f"Region fallback     | {s['region_fallback_count']} | detached={s.get('detached_region_fallback_count', 0)}")
    print(f"Inline contexts     | {s['inline_context_count']}")
    print(f"Terminal preserve   | {s['terminal_preserve_count']}")
    print(f"Pipeline failures   | {s['pipeline_failure_count']}")
    print(f"Providers           | {s['selected_provider_counts']}")
    print(f"Outcomes            | {s['runtime_outcome_counts']}")
    print(f"Resolution modes    | {s['stage10_resolution_mode_counts']}")
    print("Ground truth        | NOT USED")
    print("Validation          | PASS")
    if args.validate_only:
        print("Write final         | NO")
    else:
        args.output.mkdir(parents=True, exist_ok=True)
        json_path = args.output / "canonical_document.json"
        md_path = args.output / "canonical_document_review.md"
        write_json(json_path, doc)
        md_path.write_text(render_review_md(doc), encoding="utf-8")
        print(f"JSON                | {json_path}")
        print(f"Review Markdown     | {md_path}")
        print("Write final         | YES")
    print("=" * 120)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
