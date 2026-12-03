"""将机器可读的证据清单渲染成人工诊断报告。"""

from __future__ import annotations

import json
from typing import Any

from .evidence_common import NON_TEXT_UNASSESSED


def render_markdown(manifest: dict[str, Any]) -> str:
    lines = [
        "# Stage 7 Native Evidence Manifest",
        "",
        f"- 文件：{manifest.get('source_file')}",
        f"- 页数：{manifest.get('page_count')}",
        f"- Stage7 版本：{manifest.get('version')}",
        f"- Quality Gate：{manifest.get('quality_gate_completed')}",
        f"- PDF reopened：{manifest.get('pdf_reopened')}",
        "",
        "> ACCOUNTED_* / ACCOUNTED_FINAL_FLOW 只代表 Stage1~6 最终机器结果已有 native 证据可解释，不代表解析质量正确。真正质量裁决在 Stage8。",
        "> Stage7 不读取 readable_final.md；Stage6 normalized_text_flow.json 是最终机器 authority。",
        "",
        "| page | type | section | zone | S4 | S6 reading | words(text/table/noise/final-flow/unresolved) | regions | non-text |",
        "|---:|---|---|---|---|---|---|---:|---:|",
    ]

    for page in manifest.get("pages", []):
        profile = page.get("page_profile", {})
        structure = page.get("document_structure", {})
        upstream = page.get("upstream_status", {})
        wa = page.get("word_accounting", {})
        status_counts = page.get("region_status_counts", {})
        word_cell = (
            f"{wa.get('accounted_text_word_count', 0)}/"
            f"{wa.get('accounted_table_word_count', 0)}/"
            f"{wa.get('accounted_noise_word_count', 0)}/"
            f"{wa.get('accounted_final_flow_word_count', 0)}/"
            f"{wa.get('unaccounted_native_word_count', 0)}"
        )
        lines.append(
            "| "
            + " | ".join(
                [
                    str(page.get("page_number")),
                    str(profile.get("primary_type") or ""),
                    str(structure.get("section_id") or ""),
                    str(structure.get("zone_type") or ""),
                    str(upstream.get("stage4_validation") or ""),
                    str(upstream.get("stage6_reading_status") or ""),
                    word_cell,
                    str(page.get("region_count", 0)),
                    str(status_counts.get(NON_TEXT_UNASSESSED, 0)),
                ]
            )
            + " |"
        )

    lines.extend(["", "## Summary", "", "```json"])
    lines.append(json.dumps(manifest.get("summary", {}), ensure_ascii=False, indent=2))
    lines.extend(["```", ""])
    return "\n".join(lines)
