"""将机器可读的质量判定渲染成人工诊断报告。"""

from __future__ import annotations

import json
from typing import Any

from .gate_page import safe_float


def render_markdown(result: dict[str, Any]) -> str:
    summary = result["summary"]
    lines: list[str] = []

    lines.append("# Stage 8 Quality Gate")
    lines.append("")
    lines.append(f"- 文件：{result.get('source_file')}")
    lines.append(f"- 页数：{result.get('page_count')}")
    lines.append(f"- Stage8 版本：{result.get('version')}")
    lines.append(f"- Scope：{result.get('scope')}")
    lines.append(f"- Document status：{summary.get('document_status')}")
    lines.append("")
    lines.append("> Stage8 v0.3.2 先用 Stage1~7 证据区分 HARD_PASS / HARD_FALLBACK / UNCERTAIN_NEEDS_PROBE；只对 UNCERTAIN 页做轻量视觉 probe。Probe 只回答 preserve 还是 generic region fallback，不再提前决定 OCR/layout/vision；tiny 公式/行内 raster 会按通用空间证据形成局部上下文后一次交给 Stage9，并对上下文已覆盖的小区域去重。")
    lines.append("")
    lines.append("| page | gate-state | type | section | decision | route | route-conf | completeness | useful-native | non-text | region-fallback | inline-contexts | preserve |")
    lines.append("|---:|---|---|---|---|---|---|---|---:|---:|---:|---:|---:|")

    for page in result.get("pages", []):
        obs = page.get("observations", {})
        nta = page.get("non_text_assessment", {})
        lines.append(
            "| {page} | {gate} | {ptype} | {section} | {decision} | {route} | {conf} | {complete} | {useful} | {nontext} | {rfb} | {clusters} | {preserve} |".format(
                page=page.get("page_number"),
                gate=page.get("gate_state"),
                ptype=obs.get("primary_type"),
                section=obs.get("section_id") or "",
                decision=page.get("decision"),
                route=page.get("route"),
                conf=page.get("route_confidence"),
                complete=nta.get("content_completeness"),
                useful=obs.get("useful_native_word_count"),
                nontext=obs.get("non_text_unassessed_region_count"),
                rfb=len(nta.get("region_fallback_required_region_ids") or []),
                clusters=len(nta.get("inline_raster_clusters") or []),
                preserve=len(nta.get("preserve_region_ids") or []),
            )
        )

    lines.append("")
    lines.append("## Summary")
    lines.append("")
    lines.append("```json")
    lines.append(json.dumps(summary, ensure_ascii=False, indent=2))
    lines.append("```")
    lines.append("")

    lines.append("## Region Raster Probe")
    lines.append("")
    lines.append("| page | region | geom-class | raster-class | final-action | area | text | struct | photo | hints | conf |")
    lines.append("|---:|---|---|---|---|---:|---:|---:|---:|---|---|")
    for page in result.get("pages", []):
        nta = page.get("non_text_assessment") or {}
        for region in nta.get("regions", []):
            geom = region.get("geometry") or {}
            probe = region.get("raster_probe") or {}
            metrics = probe.get("metrics") or {}
            hints = probe.get("probe_hints") or {}
            hint_text = ",".join(k for k in ("text_like", "structure_like", "photo_like", "conflicting_signals") if hints.get(k)) or "-"
            lines.append(
                "| {page} | {rid} | {gcls} | {rcls} | {action} | {area:.4f} | {ts:.3f} | {ss:.3f} | {ps:.3f} | {hints} | {conf} |".format(
                    page=page.get("page_number"), rid=region.get("region_id"), gcls=region.get("classification"),
                    rcls=probe.get("classification"), action=region.get("action"), area=safe_float(geom.get("area_ratio")),
                    ts=safe_float(metrics.get("text_score")), ss=safe_float(metrics.get("structure_score")),
                    ps=safe_float(metrics.get("photo_score")), hints=hint_text, conf=probe.get("probe_confidence"),
                )
            )

    lines.append("")
    lines.append("## Inline Raster Contexts")
    lines.append("")
    found_cluster = False
    for page in result.get("pages", []):
        for cluster in (page.get("non_text_assessment") or {}).get("inline_raster_clusters") or []:
            found_cluster = True
            lines.append(f"### Page {page.get('page_number')} — {cluster.get('cluster_id')}")
            lines.append("")
            lines.append(f"- mode：{cluster.get('context_mode')}")
            lines.append(f"- members：{', '.join(cluster.get('member_region_ids') or [])}")
            lines.append(f"- context regions：{', '.join(cluster.get('context_region_ids') or [])}")
            lines.append(f"- context bbox：{json.dumps(cluster.get('context_bbox'), ensure_ascii=False)}")
            lines.append(f"- action：{cluster.get('action')}")
            lines.append(f"- reason：{cluster.get('reason')}")
            crop = ((cluster.get("raster_probe") or {}).get("debug_crop"))
            if crop:
                lines.append(f"- debug crop：{crop}")
            lines.append("")
    if not found_cluster:
        lines.append("无。")
        lines.append("")

    lines.append("## Page Fallback")
    lines.append("")
    fallback_pages = summary.get("fallback_required_pages", [])
    if fallback_pages:
        for page_number in fallback_pages:
            page = next((item for item in result.get("pages", []) if item.get("page_number") == page_number), None)
            if not page:
                continue
            lines.append(f"### Page {page_number} — {page.get('decision')}")
            lines.append("")
            lines.append(f"- route：{page.get('route')}")
            lines.append(f"- route confidence：{page.get('route_confidence')}")
            lines.append(f"- reason：{page.get('reason')}")
            fact_codes = [fact.get("code") for fact in page.get("risk_facts", []) if fact.get("severity") in {"high", "medium"}]
            lines.append("- risk facts：" + (", ".join(str(x) for x in fact_codes) or "none"))
            lines.append("")
    else:
        lines.append("无。")
        lines.append("")

    lines.append("## Region Fallback Required")
    lines.append("")
    found = False
    for page in result.get("pages", []):
        nta = page.get("non_text_assessment") or {}
        ids = nta.get("region_fallback_required_region_ids") or []
        clusters = nta.get("inline_raster_clusters") or []
        if ids or clusters:
            found = True
            parts = []
            if ids:
                parts.append("regions=" + ", ".join(ids))
            if clusters:
                parts.append("contexts=" + ", ".join(str(c.get("cluster_id")) for c in clusters))
            covered = nta.get("covered_by_inline_context_region_ids") or []
            if covered:
                parts.append("covered=" + ", ".join(covered))
            lines.append(f"- Page {page.get('page_number')}: {'; '.join(parts)}")
    if not found:
        lines.append("无。")
    lines.append("")

    return "\n".join(lines).rstrip() + "\n"
