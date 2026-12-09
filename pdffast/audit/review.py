"""读取已有解析产物，生成文档结构边界审计报告。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from .structure_boundary import VERSION, audit


def load_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"JSON root must be object: {path}")
    return value


def render_md(result: dict[str, Any]) -> str:
    s = result["summary"]
    c = result["checks"]
    n = result["native_route"]
    lines = [
        "# 文档结构边界审计",
        "",
        f"- Source: `{result.get('source_file')}`",
        f"- Status: **{result.get('status')}**",
        "- Ground Truth used: `False`",
        "",
        "## Core invariants",
        "",
    ]
    labels = {
        "canonical_backbone_exact_stage6_ids_and_order": "Canonical keeps native record IDs and order",
        "canonical_base_records_exact_stage6": "Canonical keeps native base record fields",
        "canonical_sections_exact_stage6": "Canonical keeps native sections",
        "canonical_semantic_order_matches_stage6": "Canonical section order matches the native text flow",
        "canonical_native_paragraph_authority_unchanged": "Native paragraph text/provenance unchanged in canonical",
        "stage10_2_native_paragraph_relative_order_preserved": "Renderer preserves native paragraph relative order",
        "region_only_on_original_non_text_anchors": "REGION fallback stays on original non-text visual anchors (image/vector)",
        "region_anchor_order_monotonic": "REGION anchors remain monotonic in native record order",
        "region_confirmed_image_count_matches": "Confirmed source-image counts agree with the canonical and rendered summaries",
        "detached_region_overlays_are_source_only_and_rendered": "Detached REGION overlays are proven source-only evidence and rendered explicitly",
        "region_accounting_closes_anchored_plus_detached": "REGION accounting closes across anchored records plus detached overlays",
        "inline_suppression_subset_of_fully_contained": "INLINE suppresses only fully-contained native records",
        "inline_partial_overlap_not_suppressed": "INLINE partial-overlap native records remain unsuppressed",
        "inline_targets_page_local_and_overlap_backed": "INLINE targets are page-local and overlap-backed",
        "page_ocr_fallback_pages_exactly_match_ocr_required": "PAGE OCR fallback pages match OCR_REQUIRED quality decisions",
        "page_ocr_fallback_sources_are_page_local": "PAGE OCR fallback supersedes only page-local native records",
        "page_ocr_fallback_uses_physical_page_boundary": "PAGE OCR fallback is bounded by the physical page; native image_ref is optional",
        "page_layout_fallback_pages_exactly_match_layout_required": "PAGE layout fallback pages match LAYOUT_FALLBACK_REQUIRED quality decisions",
        "page_layout_fallback_sources_are_page_local": "PAGE layout fallback supersedes only page-local native records",
        "page_fallback_paragraph_modes_match_stage8_decision": "Non-NATIVE paragraph modes occur only on matching full-page fallback pages",
        "no_unexpected_native_route_paragraph_disposition": "No unexpected render disposition on native-route paragraphs",
    }
    for key, label in labels.items():
        lines.append(f"- {'PASS' if c.get(key) else 'FAIL'} — {label}")

    lines += [
        "",
        "## Counts",
        "",
        f"- Native records: {s['stage6_record_count']}",
        f"- Canonical records: {s['canonical_record_count']}",
        f"- Native paragraphs: {s['stage6_paragraph_count']}",
        f"- Native-route pages: {s['native_route_page_count']} (NATIVE_PASS={s['strict_native_page_count']}, NATIVE_PASS_WITH_NON_TEXT={s['native_with_non_text_page_count']})",
        f"- Native-route paragraphs: {s['native_route_paragraph_count']}",
        f"- REGION fallback overlays: {s['region_fallback_overlay_count']} | anchored records={s['region_fallback_record_count']} | detached={s['detached_region_fallback_count']} | confirmed images={s.get('region_confirmed_image_count', 0)}",
        f"- INLINE contexts: {s['inline_context_count']} | full-contained records={s['inline_full_contained_record_count']} | partial-overlap records={s['inline_partial_overlap_record_count']} | renderer-suppressed={s['inline_renderer_suppressed_record_count']}",
        f"- OCR_REQUIRED pages: {s['ocr_required_page_count']} | PAGE OCR fallback records={s['page_ocr_fallback_record_count']} | without native image_ref={s['page_ocr_without_stage6_image_ref_page_count']}",
        f"- LAYOUT_FALLBACK_REQUIRED pages: {s['layout_fallback_required_page_count']} | PAGE layout fallback records={s['page_layout_fallback_record_count']}",
        f"- DocumentUnits: {s['document_unit_count']} | boundary markers={s['document_unit_marker_count']} | semantic audit={result['document_unit_audit']['status']}",
        "",
        "## Native paragraph dispositions",
        "",
    ]
    for key, value in sorted(n["paragraph_disposition_counts"].items()):
        lines.append(f"- `{key}`: {value}")

    if result["validation"]["errors"]:
        lines += ["", "## Errors", ""]
        for x in result["validation"]["errors"]:
            lines.append(f"- {x}")
    if result["validation"]["warnings"]:
        lines += ["", "## Warnings", ""]
        for x in result["validation"]["warnings"]:
            lines.append(f"- {x}")

    lines += [
        "",
        "## Interpretation",
        "",
        "审计通过表示原生记录顺序保留，区域和内联补充遵守锚点边界，整页替换与质量判定的物理页对应。",
        "",
        "审计只检查结构、定位和渲染结果的一致性。原文准确性和 OCR 内容质量由专门的质量检查覆盖。",
        "",
    ]
    return "\n".join(lines)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="检查原生文本流、规范文档和 Markdown 的结构边界")
    p.add_argument("--native-flow", required=True)
    p.add_argument("--quality-gate", required=True)
    p.add_argument("--canonical", required=True)
    p.add_argument("--render-manifest", required=True)
    p.add_argument("--markdown", help="Rendered Markdown; defaults to the path declared by render manifest")
    p.add_argument("--output", required=True)
    return p.parse_args()


def main() -> int:
    a = parse_args()
    out = Path(a.output)
    out.mkdir(parents=True, exist_ok=True)
    manifest = load_json(Path(a.render_manifest))
    markdown_path = a.markdown or (manifest.get("outputs") or {}).get("llm_ready_markdown")
    markdown = Path(markdown_path).read_text(encoding="utf-8") if markdown_path and Path(markdown_path).is_file() else None
    result = audit(
        load_json(Path(a.native_flow)),
        load_json(Path(a.quality_gate)),
        load_json(Path(a.canonical)),
        manifest,
        markdown=markdown,
    )
    (out / "structure_boundary_audit.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "structure_boundary_audit.md").write_text(render_md(result), encoding="utf-8")

    print("=" * 112)
    print(f"文档结构边界审计 | version={VERSION} | source={result.get('source_file')}")
    print("=" * 112)
    s = result["summary"]
    c = result["checks"]
    print(f"Native records      | {s['stage6_record_count']}")
    print(f"Canonical records   | {s['canonical_record_count']}")
    print(f"Native route pages  | {s['native_route_page_count']} = PASS:{s['strict_native_page_count']} + PASS_WITH_NON_TEXT:{s['native_with_non_text_page_count']}")
    print(f"Native paragraphs   | {s['native_route_paragraph_count']}")
    print(f"REGION              | overlays={s['region_fallback_overlay_count']} anchored={s['region_fallback_record_count']} detached={s['detached_region_fallback_count']}")
    print(f"INLINE              | {s['inline_context_count']} contexts | full={s['inline_full_contained_record_count']} partial={s['inline_partial_overlap_record_count']} suppressed={s['inline_renderer_suppressed_record_count']}")
    print(f"PAGE fallback       | {s['page_fallback_record_count']} | OCR_REQUIRED={s['ocr_required_page_count']} | LAYOUT_REQUIRED={s['layout_fallback_required_page_count']}")
    print(f"Backbone exact      | {'PASS' if c['canonical_backbone_exact_stage6_ids_and_order'] else 'FAIL'}")
    print(f"Native text stable  | {'PASS' if c['canonical_native_paragraph_authority_unchanged'] else 'FAIL'}")
    print(f"Native order stable | {'PASS' if c['stage10_2_native_paragraph_relative_order_preserved'] else 'FAIL'}")
    print(f"REGION boundary     | {'PASS' if c['region_only_on_original_non_text_anchors'] and c['detached_region_overlays_are_source_only_and_rendered'] and c['region_accounting_closes_anchored_plus_detached'] else 'FAIL'}")
    print(f"INLINE boundary     | {'PASS' if c['inline_suppression_subset_of_fully_contained'] and c['inline_partial_overlap_not_suppressed'] and c['inline_targets_page_local_and_overlap_backed'] else 'FAIL'}")
    print(
        f"PAGE boundary       | "
        f"{'PASS' if c['page_ocr_fallback_pages_exactly_match_ocr_required'] and c['page_ocr_fallback_sources_are_page_local'] and c['page_ocr_fallback_uses_physical_page_boundary'] and c['page_layout_fallback_pages_exactly_match_layout_required'] and c['page_layout_fallback_sources_are_page_local'] and c['page_fallback_paragraph_modes_match_stage8_decision'] else 'FAIL'}"
    )
    print(f"Validation          | {'PASS' if result['validation']['pass'] else 'FAIL'}")
    if result["validation"]["errors"]:
        for e in result["validation"]["errors"]:
            print(f"  ERROR: {e}")
    if result["validation"]["warnings"]:
        for w in result["validation"]["warnings"]:
            print(f"  WARN : {w}")
    print(f"JSON                | {out / 'structure_boundary_audit.json'}")
    print(f"Markdown            | {out / 'structure_boundary_audit.md'}")
    print("=" * 112)
    return 0 if result["validation"]["pass"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
