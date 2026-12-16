"""按既有文件格式保存机器结果，并从文本流记录生成 Markdown 视图。"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from pdffast._json_artifact import write_json_artifact

from .normalized import records_by_start_page
from .shared import TextFlowResult


def render_reading_order_markdown(
    result: dict[str, Any],
) -> str:
    """列出各页阅读顺序、排除项及布局风险。"""
    lines: list[str] = [
        "# Stage 6.2 Reading Order",
        "",
        f"- 文件：{result.get('source_file')}",
        f"- 页数：{result.get('page_count')}",
        f"- 多栏页：{result.get('multi_column_pages')}",
        f"- 相比 Stage4 顺序发生变化的页：{result.get('reordered_pages')}",
        f"- ambiguity：{result.get('ambiguity_count')}",
        f"- invalid block：{result.get('invalid_block_count')}",
        f"- 从逻辑 reading order 排除的已确认噪声块：{result.get('excluded_noise_block_count')}",
        f"  - page number block：{result.get('excluded_page_number_block_count')}",
        f"  - watermark block：{result.get('excluded_watermark_block_count')}",
        f"  - boundary footer table：{result.get('excluded_boundary_footer_table_block_count')}",
        f"  - boundary footer text：{result.get('excluded_boundary_footer_text_block_count')}",
        f"- bottom ancillary block：{result.get('ancillary_block_count')}",
        f"- 被拆分的 Stage4 宽文本块：{result.get('split_source_block_count')}",
        f"- 新增逻辑 fragments：{result.get('logical_fragment_count')}",
        f"- 确认真跨栏 text：{result.get('true_span_text_count')}",
        f"- 水印虚假拉宽→left：{result.get('noise_inflated_left_count')}",
        f"- 水印虚假拉宽→right：{result.get('noise_inflated_right_count')}",
        f"- 证据不足仍保留 span：{result.get('insufficient_span_text_count')}",
        f"- gutter 判断忽略的 watermark region：{result.get('ignored_watermark_region_count')}",
        f"- 含 ignored watermark 的页：{result.get('pages_with_ignored_watermark_regions')}",
        "- 当前只恢复逻辑 reading units，不合并段落、不改 Stage4 原 block。",
        "",
    ]

    for page in result.get(
        "pages",
        [],
    ):
        lines.extend(
            [
                f"## PDF 第 {page['page_number']} 页",
                "",
                (
                    f"- mode: `{page['mode']}`"
                    f" | status: `{page['status']}`"
                    f" | confidence: `{page['confidence']}`"
                    f" | multi_column: `{page['multi_column']}`"
                ),
                (
                    f"- blocks={page['block_count']}"
                    f" | ordered={page['ordered_block_count']}"
                    f" | ambiguity={page['ambiguity_count']}"
                    f" | invalid={page['invalid_block_count']}"
                    f" | excluded_noise={page['excluded_noise_block_count']}"
                    f" | ancillary={page['ancillary_block_count']}"
                    f" | footer_text={page['footer_text_excluded_count']}"
                    f" | split={page['split_source_block_count']}"
                    f" | reordered={page['reordered_from_stage4']}"
                ),
                "",
                "| 顺序 | block_id | source_block | fragment | 类型 | 列角色 | flow_role | role_override | font | top | x0 | 内容预览 |",
                "|---:|---|---|---|---|---|---|---|---:|---:|---:|---|",
            ]
        )

        for item in page.get(
            "reading_order",
            [],
        ):
            bbox = item[
                "bbox"
            ]

            preview = (
                item.get(
                    "text_preview"
                )
                or ""
            )

            preview = (
                preview
                .replace("|", "\\|")
                .replace("\n", " ")
            )

            lines.append(
                "| "
                + str(
                    item[
                        "reading_order"
                    ]
                )
                + " | "
                + str(
                    item.get(
                        "block_id"
                    )
                    or "-"
                )
                + " | "
                + str(
                    item.get(
                        "source_block_id"
                    )
                    or "-"
                )
                + " | "
                + str(
                    item.get(
                        "logical_fragment"
                    )
                    or "-"
                )
                + " | "
                + str(
                    item.get(
                        "block_type"
                    )
                    or "-"
                )
                + " | "
                + str(
                    item.get(
                        "column_role"
                    )
                    or "-"
                )
                + " | "
                + str(
                    item.get(
                        "flow_role"
                    )
                    or "main"
                )
                + " | "
                + str(
                    item.get(
                        "role_override_reason"
                    )
                    or "-"
                )
                + " | "
                + (
                    f"{float(item['median_font_size']):.2f}"
                    if item.get(
                        "median_font_size"
                    )
                    is not None
                    else "-"
                )
                + " | "
                + f"{float(bbox['top']):.1f}"
                + " | "
                + f"{float(bbox['x0']):.1f}"
                + " | "
                + preview
                + " |"
            )

        bottom_flow = page.get(
            "bottom_flow_diagnostics",
            {},
        )

        if (
            isinstance(
                bottom_flow,
                dict,
            )
            and bottom_flow.get(
                "status"
            )
            == "completed"
            and (
                bottom_flow.get(
                    "ancillary_count",
                    0,
                )
                or bottom_flow.get(
                    "footer_text_excluded_count",
                    0,
                )
            )
        ):
            lines.extend(
                [
                    "",
                    "### Bottom flow",
                    "",
                    (
                        "- main_font_reference="
                        + repr(
                            bottom_flow.get(
                                "column_font_reference"
                            )
                        )
                        + " | ancillary="
                        + str(
                            bottom_flow.get(
                                "ancillary_count",
                                0,
                            )
                        )
                        + " | footer_text="
                        + str(
                            bottom_flow.get(
                                "footer_text_excluded_count",
                                0,
                            )
                        )
                    ),
                ]
            )

            for detail in bottom_flow.get(
                "ancillary_items",
                [],
            ):
                lines.append(
                    "- ancillary="
                    + str(
                        detail.get(
                            "block_id"
                        )
                    )
                    + " | column="
                    + str(
                        detail.get(
                            "column"
                        )
                    )
                    + " | font_ratio="
                    + str(
                        detail.get(
                            "font_ratio"
                        )
                    )
                    + " | tier="
                    + str(
                        detail.get(
                            "evidence_tier"
                        )
                    )
                    + " | top_ratio="
                    + str(
                        detail.get(
                            "top_ratio"
                        )
                    )
                    + " | opposite_continues="
                    + str(
                        detail.get(
                            "opposite_main_continues"
                        )
                    )
                    + (
                        " | tail_gap_ratio="
                        + str(
                            detail.get(
                                "tail_gap_ratio"
                            )
                        )
                        + " | tail_top_progress_ratio="
                        + str(
                            detail.get(
                                "tail_top_progress_ratio"
                            )
                        )
                        + " | tail_bbox_overlap="
                        + str(
                            detail.get(
                                "tail_bbox_overlap"
                            )
                        )
                        + " | tail_font_delta_ratio="
                        + str(
                            detail.get(
                                "tail_font_delta_ratio"
                            )
                        )
                        if detail.get(
                            "evidence_tier"
                        )
                        == "tail_extension"
                        else ""
                    )
                )

        if page.get(
            "excluded_noise_blocks"
        ):
            lines.extend(
                [
                    "",
                    "### Excluded auto-remove noise",
                    "",
                ]
            )

            for excluded in page[
                "excluded_noise_blocks"
            ]:
                lines.append(
                    "- block="
                    + str(
                        excluded.get(
                            "block_id"
                        )
                    )
                    + " | reason="
                    + str(
                        excluded.get(
                            "reason"
                        )
                    )
                    + " | action="
                    + str(
                        excluded.get(
                            "action"
                        )
                    )
                    + " | candidates="
                    + ",".join(
                        str(value)
                        for value in excluded.get(
                            "candidate_ids",
                            [],
                        )
                    )
                    + " | text="
                    + repr(
                        excluded.get(
                            "text_preview",
                            "",
                        )
                    )
                    + (
                        " | evidence="
                        + repr(
                            excluded.get(
                                "evidence"
                            )
                        )
                        if excluded.get(
                            "evidence"
                        )
                        else ""
                    )
                )

        if page.get(
            "split_details"
        ):
            lines.extend(
                [
                    "",
                    "### Logical split",
                    "",
                ]
            )

            for detail in page[
                "split_details"
            ]:
                lines.append(
                    "- source="
                    + str(
                        detail.get(
                            "source_block_id"
                        )
                    )
                    + " -> "
                    + str(
                        detail.get(
                            "left_fragment_id"
                        )
                    )
                    + " + "
                    + str(
                        detail.get(
                            "right_fragment_id"
                        )
                    )
                    + " | gutter_lines="
                    + str(
                        detail.get(
                            "gutter_evidence_line_count"
                        )
                    )
                    + "/"
                    + str(
                        detail.get(
                            "bilateral_line_count"
                        )
                    )
                    + " | ratio="
                    + str(
                        detail.get(
                            "gutter_evidence_ratio"
                        )
                    )
                )

        if page.get(
            "ambiguities"
        ):
            lines.extend(
                [
                    "",
                    "### Ambiguity",
                    "",
                ]
            )

            for ambiguity in page[
                "ambiguities"
            ]:
                lines.append(
                    "- span="
                    + str(
                        ambiguity.get(
                            "span_block_id"
                        )
                    )
                    + " overlaps="
                    + ", ".join(
                        str(value)
                        for value
                        in ambiguity.get(
                            "overlapping_block_ids",
                            [],
                        )
                    )
                )

        if page.get(
            "invalid_blocks"
        ):
            lines.extend(
                [
                    "",
                    "### Invalid blocks",
                    "",
                ]
            )

            for invalid in page[
                "invalid_blocks"
            ]:
                lines.append(
                    "- "
                    + str(
                        invalid.get(
                            "block_id"
                        )
                    )
                    + ": "
                    + str(
                        invalid.get(
                            "reason"
                        )
                    )
                )

        lines.append("")

    return (
        "\n".join(lines)
        .rstrip()
        + "\n"
    )


def render_paragraph_markdown(
    result: dict[str, Any],
) -> str:
    """展示物理段落以及文本来源和词分配情况。"""
    lines: list[str] = [
        "# Stage 6.3 Line → Paragraph Reconstruction",
        "",
        f"- 文件：{result.get('source_file')}",
        f"- 页数：{result.get('page_count')}",
        f"- 行：{result.get('line_count')}",
        f"- 段落：{result.get('paragraph_count')}",
        f"- flow units：{result.get('flow_unit_count')}",
        f"- 空 text reading unit：{result.get('empty_text_unit_count')}",
        f"- 其中 overlap shadow：{result.get('shadowed_empty_text_unit_count')}",
        f"- 无 Stage1 word 支持：{result.get('unsupported_empty_text_unit_count')}",
        f"- 其中新增风险：{result.get('risky_unsupported_empty_text_unit_count')}",
        f"- 空 placeholder：{result.get('placeholder_empty_text_unit_count')}",
        f"- layout container：{result.get('layout_container_count')}",
        f"- data table：{result.get('data_table_count')}",
        f"- layout container ordered text：{result.get('layout_container_ordered_text_count')}",
        f"- layout container 删除的独立已确认 watermark 行：{result.get('layout_container_exact_noise_line_removed_count')}",
        f"- layout container 删除的嵌入式已确认 watermark：{result.get('layout_container_embedded_noise_removed_count')}",
        f"- 跨 text-unit 表单 label 重排：{result.get('page_cross_unit_form_label_reorder_count')}",
        f"- 已确认噪声 paragraph 删除：{result.get('confirmed_noise_paragraph_removed_count')}",
        f"- layout authority 重复正文删除：{result.get('layout_authority_duplicate_removed_count')}",
        f"- 其中 standard geometry+text：{result.get('layout_authority_standard_removed_count')}",
        f"- 其中 strong text+start-inside：{result.get('layout_authority_strong_text_removed_count')}",
        f"- suppression 总数（兼容字段）：{result.get('layout_container_native_suppression_count')}",
        f"- 继承 Stage6.2 风险页：{result.get('inherited_reading_risk_pages')}",
        "",
        "> 说明：本文件保留真实行边界；不做断词修复、不做跨页段落续接、不做 Quality Gate。",
        "",
    ]

    for page in result.get(
        "pages",
        []
    ):
        lines.extend(
            [
                f"## PDF 第 {page.get('page_number')} 页",
                "",
                (
                    f"- status: `{page.get('status')}`"
                    f" | confidence: `{page.get('confidence')}`"
                    f" | source_reading_status: `{page.get('source_reading_status')}`"
                    f" | lines={page.get('line_count')}"
                    f" | paragraphs={page.get('paragraph_count')}"
                    f" | empty_text_units={page.get('assignment_diagnostics', {}).get('empty_text_unit_count', 0)}"
                    f" | shadowed={page.get('assignment_diagnostics', {}).get('shadowed_empty_text_unit_count', 0)}"
                    f" | risky_empty={page.get('assignment_diagnostics', {}).get('risky_unsupported_empty_text_unit_count', 0)}"
                ),
                "",
            ]
        )

        table_details = page.get(
            "table_unit_diagnostics",
            [],
        )

        if table_details:
            lines.append(
                "### Table logical-flow classification"
            )
            lines.append("")

            for detail in table_details:
                lines.append(
                    (
                        f"- order={detail.get('reading_order')}"
                        f" | block={detail.get('block_id')}"
                        f" | class={detail.get('classification')}"
                        f" | rows={detail.get('row_count')}"
                        f" | cols={detail.get('max_columns')}"
                        f" | nonempty={detail.get('nonempty_cell_count')}"
                        f" | total_chars={detail.get('total_chars')}"
                        f" | longest={detail.get('longest_cell_chars')}"
                        f" | share={detail.get('longest_cell_share')}"
                        f" | zone={detail.get('zone_type')}"
                    )
                )

            lines.append("")

        native_suppressions = page.get(
            "assignment_diagnostics",
            {},
        ).get(
            "layout_container_native_suppressions",
            [],
        )

        if native_suppressions:
            lines.append(
                "### Paragraph-level layout-container authority suppression"
            )
            lines.append("")

            for detail in native_suppressions:
                lines.append(
                    (
                        f"- paragraph={detail.get('paragraph_id')}"
                        f" | container={detail.get('container_block_id')}"
                        f" | reason={detail.get('reason')}"
                        f" | mode={detail.get('authority_mode')}"
                        f" | bbox_coverage={detail.get('bbox_coverage')}"
                        f" | text_match={detail.get('text_match_coverage')}"
                        f" | intersects={detail.get('intersects_container')}"
                        f" | starts_inside={detail.get('paragraph_starts_in_container')}"
                        f" | text={repr(detail.get('text'))}"
                    )
                )

            lines.append("")

        layout_order_details = page.get(
            "assignment_diagnostics",
            {},
        ).get(
            "layout_container_ordered_text_diagnostics",
            [],
        )

        if layout_order_details:
            lines.append(
                "### Layout container ordered-text recovery"
            )
            lines.append("")

            for detail in layout_order_details:
                lines.append(
                    (
                        f"- order={detail.get('reading_order')}"
                        f" | block={detail.get('block_id')}"
                        f" | status={detail.get('status')}"
                        f" | cells={detail.get('cell_count')}"
                        f" | lines={detail.get('line_count')}"
                        f" | removed_exact_noise={detail.get('removed_exact_noise_line_count')}"
                        f" | visual_match={detail.get('matched_visual_line_count')}/{detail.get('line_count')}"
                        f" | visual_match_rate={detail.get('visual_match_rate')}"
                        f" | unreliable_cells={detail.get('unreliable_visual_order_cell_count')}"
                        f" | mode={detail.get('noise_filter_mode')}"
                    )
                )

            lines.append("")

        empty_details = page.get(
            "assignment_diagnostics",
            {},
        ).get(
            "empty_text_unit_details",
            [],
        )

        if empty_details:
            lines.append(
                "### Empty text unit diagnostics"
            )
            lines.append("")

            for detail in empty_details:
                lines.append(
                    (
                        f"- order={detail.get('reading_order')}"
                        f" | block={detail.get('block_id')}"
                        f" | class={detail.get('classification')}"
                        f" | candidate_words={detail.get('candidate_word_count')}"
                        f" | claimed_elsewhere={detail.get('claimed_elsewhere_word_count')}"
                        f" | winners={detail.get('winner_reading_orders')}"
                        f" | risk={detail.get('stage63_risk')}"
                        f" | preview={repr(detail.get('text_preview'))}"
                    )
                )

            lines.append("")

        for paragraph in page.get(
            "paragraphs",
            []
        ):
            heading = (
                " heading"
                if paragraph.get(
                    "is_geometric_heading"
                )
                else ""
            )

            lines.append(
                (
                    f"### {paragraph.get('paragraph_id')}"
                    f" | {paragraph.get('flow_role')}"
                    f" | {paragraph.get('column_role')}"
                    f"{heading}"
                    f" | lines={paragraph.get('line_count')}"
                    f" | break={paragraph.get('break_reason')}"
                )
            )
            lines.append("")

            for raw_line in paragraph.get(
                "lines",
                []
            ):
                lines.append(
                    raw_line
                )

            lines.append("")

        non_text_units = [
            unit
            for unit in page.get(
                "flow_units",
                []
            )
            if unit.get(
                "unit_type"
            )
            != "paragraph"
        ]

        if non_text_units:
            lines.append(
                "### Non-text flow units"
            )
            lines.append("")

            for unit in non_text_units:
                lines.append(
                    (
                        f"- order={unit.get('flow_order')}"
                        f" | type={unit.get('unit_type')}"
                        f" | block={unit.get('block_id')}"
                        f" | role={unit.get('column_role')}"
                    )
                )

            lines.append("")

    return (
        "\n".join(lines)
        .rstrip()
        + "\n"
    )


def join_display_lines(text: str) -> str:
    """只去机械视觉换行；不补字、不删字、不重新解析。"""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    raw_lines = text.split("\n")
    paragraphs: list[str] = []
    current = ""

    def is_ascii_alnum(char: str) -> bool:
        return bool(char) and char.isascii() and char.isalnum()

    def is_cjk(char: str) -> bool:
        if not char:
            return False
        code = ord(char)
        return (
            0x3400 <= code <= 0x4DBF
            or 0x4E00 <= code <= 0x9FFF
            or 0xF900 <= code <= 0xFAFF
        )

    for raw in raw_lines:
        line = raw.strip()

        if not line:
            if current:
                paragraphs.append(current)
                current = ""
            continue

        if not current:
            current = line
            continue

        previous = current[-1] if current else ""
        next_char = line[0] if line else ""

        if is_cjk(previous) and is_cjk(next_char):
            separator = ""
        elif is_ascii_alnum(previous) and is_ascii_alnum(next_char):
            separator = " "
        elif previous in "-‐‑‒–—":
            separator = ""
        else:
            separator = ""

        current += separator + line

    if current:
        paragraphs.append(current)

    return "\n\n".join(paragraphs)


def looks_like_heading(text: str) -> bool:
    compact = " ".join(text.split())

    if not compact or len(compact) > 60:
        return False

    patterns = [
        r"^[一二三四五六七八九十]+、",
        r"^第[一二三四五六七八九十0-9]+[章节部分]",
        r"^\d+[.、]\s*\S+",
        r"^（\d+）\s*\S+",
    ]

    return any(
        re.search(pattern, compact)
        for pattern in patterns
    )


def same_heading(a: str, b: str) -> bool:
    def normalize(value: str) -> str:
        return re.sub(r"\s+", "", value or "").strip("#：:、. ")

    left = normalize(a)
    right = normalize(b)

    return bool(
        left
        and right
        and (
            left == right
            or left in right
            or right in left
        )
    )


def render_readable_final_markdown(
    normalized: dict[str, Any],
) -> str:
    """
    纯展示层：只消费 文本流整理 final normalized result。

    禁止：
    - 读取表格恢复、快照或噪声证据；
    - 再次删除 watermark/page number；
    - 再次恢复 logical table；
    - 再次决定 table/paragraph 去重。
    """
    page_index = {
        int(page["page_number"]): page
        for page in normalized.get("page_index", [])
        if isinstance(page, dict)
        and page.get("page_number") is not None
    }

    records_by_page = records_by_start_page(normalized)
    all_pages = sorted(
        set(page_index)
        | set(records_by_page)
    )

    lines: list[str] = []
    previous_section: str | None = None

    for page_number in all_pages:
        idx = page_index.get(page_number, {})
        section_title = str(
            idx.get("section_title")
            or idx.get("section_id")
            or ""
        ).strip()
        records = records_by_page.get(page_number, [])

        lines.append(f"<!-- page: {page_number} -->")
        lines.append("")

        first_paragraph_text = ""

        for record in records:
            if record.get("record_type") != "paragraph":
                continue

            if str(
                record.get("effective_visibility")
                or "visible"
            ) != "visible":
                continue

            first_paragraph_text = join_display_lines(
                str(record.get("text") or "")
            ).strip()

            if first_paragraph_text:
                break

        if (
            section_title
            and section_title != "封面"
            and section_title != previous_section
            and not same_heading(
                section_title,
                first_paragraph_text,
            )
        ):
            lines.append(section_title)
            lines.append("")

        previous_section = section_title or previous_section
        emitted_any = False
        logical_continuation_only = False

        for record in records:
            record_type = str(record.get("record_type") or "")

            if record_type == "paragraph":
                visibility = str(
                    record.get("effective_visibility")
                    or "visible"
                )

                if visibility != "visible":
                    continue

                paragraph_text = join_display_lines(
                    str(record.get("text") or "")
                ).strip()

                if not paragraph_text:
                    continue

                # readable_final 不再制造 Markdown heading。
                # 标题/章节结构由 normalized_text_flow.json 的 section 元数据承担；
                # 这里仅忠实输出文字，避免 1.xxx / （1）xxx 被误变成 ##。
                lines.append(paragraph_text)

                lines.append("")
                emitted_any = True
                continue

            if record_type == "table_ref":
                visibility = str(
                    record.get("effective_visibility")
                    or "visible"
                )

                if visibility == "suppressed_duplicate":
                    continue

                materialization = str(
                    record.get("materialization_status")
                    or ""
                )

                if materialization == "logical_continuation_merged_to_previous_start_page":
                    logical_continuation_only = True
                    continue

                table_text = str(
                    record.get("table_display_text")
                    or record.get("table_text")
                    or ""
                ).strip()

                if table_text:
                    lines.append(table_text)
                    lines.append("")
                    emitted_any = True
                else:
                    lines.append("> [表格区域：Stage6 final flow 未物化出可读表格内容]")
                    lines.append("")
                    emitted_any = True

                continue

            if record_type == "image_ref":
                lines.append("> [图片区域：当前主解析未识别图片内文字]")
                lines.append("")
                emitted_any = True
                continue

            if record_type == "vector_ref":
                lines.append("> [图形/向量区域]")
                lines.append("")
                emitted_any = True
                continue

        if not emitted_any and logical_continuation_only:
            lines.append("> [跨页表格续接：本页内容已合并到上一页开始的逻辑行]")
            lines.append("")
            emitted_any = True

        if not emitted_any:
            lines.append("> [当前 Stage6 最终结果没有可读文本]")
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"

def render_normalized_text_flow_markdown(
    result: dict[str, Any],
) -> str:
    """按章节展示规范化记录及其来源页。"""
    records_by_id = {
        str(record["record_id"]):
            record
        for record in result.get(
            "records",
            [],
        )
        if isinstance(
            record,
            dict,
        )
        and record.get(
            "record_id"
        )
    }

    lines: list[str] = [
        "# Stage 6.6 Final Native Text Flow",
        "",
        f"- 文件：{result.get('source_file')}",
        f"- 页数：{result.get('page_count')}",
        f"- 状态：{result.get('status')}",
        f"- logical paragraphs：{result.get('logical_paragraph_count')}",
        f"- records：{result.get('record_count')}",
        f"- non-text refs：{result.get('non_text_reference_count')}",
        f"- partial source pages：{result.get('partial_source_pages')}",
        "",
        "> 这是 Stage1~6 的最终 native 机器结果，但不是最终 LLM-ready Document。"
        " Stage6.6 已正式物化 Stage5 table recovery，并落实已确认的表格噪声清理；"
        "不做断词修复、不做语义补写、不做 OCR / Quality Gate。"
        " image/vector 继续保留引用。",
        "",
    ]

    for section in result.get(
        "sections",
        [],
    ):
        title = (
            section.get(
                "section_title"
            )
            or section.get(
                "section_id"
            )
            or section.get(
                "section_key"
            )
        )

        lines.extend(
            [
                f"## {title}",
                "",
                (
                    f"_pages={section.get('page_numbers')}"
                    f" | zone={section.get('zone_type')}_"
                ),
                "",
            ]
        )

        for record_id in section.get(
            "record_ids",
            [],
        ):
            record = records_by_id.get(
                str(
                    record_id
                )
            )

            if record is None:
                continue

            if (
                record.get(
                    "record_type"
                )
                == "paragraph"
            ):
                source_pages = record.get(
                    "source_pages",
                    [],
                )

                lines.append(
                    (
                        f"<!-- {record.get('record_id')}"
                        f" | logical={record.get('logical_paragraph_id')}"
                        f" | pages={source_pages}"
                        f" | paragraphs={record.get('source_paragraph_ids')} -->"
                    )
                )

                lines.append(
                    record.get(
                        "text",
                        "",
                    )
                )
                lines.append("")
                continue

            lines.append(
                (
                    f"> [{str(record.get('record_type')).upper()}"
                    f" | PDF page {record.get('source_page')}"
                    f" | block={record.get('block_id')}]"
                )
            )
            lines.append("")

    return (
        "\n".join(
            lines
        ).rstrip()
        + "\n"
    )


def page_range_text(
    pages: list[int],
) -> str:
    if not pages:
        return "-"

    if len(pages) <= 12:
        return ", ".join(
            str(page)
            for page in pages
        )

    return (
        ", ".join(
            str(page)
            for page in pages[:10]
        )
        + f", ... 共{len(pages)}页"
    )


def render_markdown(
    result: dict[str, Any],
) -> str:
    """展示噪声候选、建议动作和发生位置。"""
    lines: list[str] = [
        "# Stage 6.1 Noise Candidates",
        "",
        f"- 文件：{result['source_file']}",
        f"- 页数：{result['page_count']}",
        f"- 候选组：{result['candidate_count']}",
        "- 当前只识别并给出建议动作，不删除任何正文。",
        "",
        "## 汇总",
        "",
        "| 类型 | 候选组 | occurrence |",
        "|---|---:|---:|",
    ]

    all_types = (
        "page_number",
        "repeated_header",
        "repeated_footer",
        "watermark",
    )

    for candidate_type in all_types:
        lines.append(
            "| "
            + candidate_type
            + " | "
            + str(
                result[
                    "candidate_type_counts"
                ].get(
                    candidate_type,
                    0,
                )
            )
            + " | "
            + str(
                result[
                    "occurrence_type_counts"
                ].get(
                    candidate_type,
                    0,
                )
            )
            + " |"
        )

    lines.extend(
        [
            "",
            "## 动作汇总",
            "",
            "| action | 候选组 |",
            "|---|---:|",
            f"| auto_remove | {result['action_counts'].get('auto_remove', 0)} |",
            f"| keep_first | {result['action_counts'].get('keep_first', 0)} |",
            f"| review | {result['action_counts'].get('review', 0)} |",
            "",
            "## 候选详情",
            "",
        ]
    )

    for candidate in result[
        "noise_candidates"
    ]:
        lines.extend(
            [
                "### "
                + candidate[
                    "candidate_id"
                ],
                "",
                f"- 类型：{candidate['type']}",
                f"- 子类型：{candidate.get('subtype', '-')}",
                f"- 文本：`{candidate.get('text', '')}`",
                f"- 页：{page_range_text(candidate.get('pages', []))}",
                f"- 原因：{candidate.get('reason', '')}",
                f"- 建议动作：`{candidate.get('action', 'review')}`",
                f"- 动作原因：{candidate.get('action_reason', '')}",
                (
                    f"- 分组模式：`{candidate.get('grouping_mode')}`"
                    if candidate.get("grouping_mode")
                    else ""
                ),
                (
                    f"- 最大页距：{candidate.get('max_page_gap')}"
                    if candidate.get("max_page_gap") is not None
                    else ""
                ),
                (
                    f"- 原始文本种类：{candidate.get('distinct_text_count')}"
                    if candidate.get("distinct_text_count") is not None
                    else ""
                ),
                "",
                "| PDF页 | x_ratio | y_ratio | section | zone |",
                "|---:|---:|---:|---|---|",
            ]
        )

        for occurrence in candidate.get(
            "occurrences",
            [],
        ):
            lines.append(
                "| "
                + str(
                    occurrence[
                        "page_number"
                    ]
                )
                + " | "
                + f"{float(occurrence.get('x_ratio', 0.0)):.3f}"
                + " | "
                + f"{float(occurrence.get('y_ratio', 0.0)):.3f}"
                + " | "
                + str(
                    occurrence.get(
                        "section_id"
                    )
                    or "-"
                )
                + " | "
                + str(
                    occurrence.get(
                        "zone_type"
                    )
                    or "-"
                )
                + " |"
            )

        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def write_text_flow_result(
    flow: TextFlowResult,
    output_dir: Path,
    *,
    include_markdown: bool = True,
    include_cross_page_details: bool = True,
    compact_diagnostics: bool = False,
) -> str:
    """保存文本流机器结果，按需写出跨页明细和 Markdown 视图。"""
    output_dir = Path(output_dir)
    output_dir.mkdir(
        parents=True,
        exist_ok=True,
    )
    json_artifacts = {
        "noise_candidates.json": flow.noise,
        "reading_order.json": flow.reading_order,
        "paragraphs.json": flow.paragraphs,
        "cross_page_paragraphs.json": flow.cross_page_paragraphs,
    }
    if not include_cross_page_details:
        del json_artifacts["cross_page_paragraphs.json"]
    for name, value in json_artifacts.items():
        with (output_dir / name).open("w", encoding="utf-8") as file:
            json.dump(
                value,
                file,
                ensure_ascii=False,
                indent=None if compact_diagnostics else 2,
                separators=(",", ":") if compact_diagnostics else None,
            )

    digest = write_json_artifact(output_dir / "normalized_text_flow.json", flow.normalized_flow)
    if not include_markdown:
        return digest

    (output_dir / "noise_candidates.md").write_text(
        render_markdown(flow.noise),
        encoding="utf-8",
    )
    (output_dir / "reading_order.md").write_text(
        render_reading_order_markdown(flow.reading_order),
        encoding="utf-8",
    )
    (output_dir / "paragraphs.md").write_text(
        render_paragraph_markdown(flow.paragraphs),
        encoding="utf-8",
    )
    (output_dir / "normalized_text_flow.md").write_text(
        render_normalized_text_flow_markdown(flow.normalized_flow),
        encoding="utf-8",
    )
    (output_dir / "readable_final.md").write_text(
        render_readable_final_markdown(flow.normalized_flow),
        encoding="utf-8",
    )
    return digest
