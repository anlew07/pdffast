"""解析服务商明确输出的 Markdown、HTML 和 LaTeX 结构。"""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from typing import Any


class _TextHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def text(self) -> str:
        return "".join(self.parts)


def strip_html(fragment: str) -> str:
    parser = _TextHTMLParser()
    parser.feed(fragment)
    parser.close()
    return html.unescape(parser.text())


TABLE_RE = re.compile(
    r"<table\b[^>]*>.*?</table>",
    flags=re.IGNORECASE | re.DOTALL,
)

ROW_RE = re.compile(
    r"<tr\b[^>]*>(.*?)</tr>",
    flags=re.IGNORECASE | re.DOTALL,
)

CELL_RE = re.compile(
    r"<t([dh])\b([^>]*)>(.*?)</t\1>",
    flags=re.IGNORECASE | re.DOTALL,
)

BLOCK_FORMULA_RE = re.compile(
    r"\$\$(.*?)\$\$",
    flags=re.DOTALL,
)

INLINE_FORMULA_RE = re.compile(
    r"(?<!\$)\$(?!\$)(.+?)(?<!\$)\$(?!\$)",
    flags=re.DOTALL,
)

IMAGE_RE = re.compile(
    r"!\[([^\]]*)\]\(([^)]*)\)"
)

LINK_RE = re.compile(
    r"\[([^\]]+)\]\(([^)]+)\)"
)


def _int_attr(attrs: str, name: str) -> int:
    m = re.search(
        rf"\b{name}\s*=\s*[\"']?(\d+)",
        attrs,
        flags=re.IGNORECASE,
    )
    if not m:
        return 1
    try:
        return int(m.group(1))
    except ValueError:
        return 1


def parse_html_table(
    table_html: str,
    table_index: int,
) -> dict[str, Any]:
    rows: list[list[dict[str, Any]]] = []

    for row_index, row_match in enumerate(
        ROW_RE.finditer(table_html)
    ):
        row_html = row_match.group(1)
        cells: list[dict[str, Any]] = []

        for cell_index, cell_match in enumerate(
            CELL_RE.finditer(row_html)
        ):
            tag = cell_match.group(1).lower()
            attrs = cell_match.group(2)
            inner = cell_match.group(3)

            cell_text = re.sub(
                r"\s+",
                " ",
                strip_html(inner),
            ).strip()

            cells.append(
                {
                    "row_index": row_index,
                    "cell_index": cell_index,
                    "kind": (
                        "header"
                        if tag == "h"
                        else "cell"
                    ),
                    "text": cell_text,
                    "rowspan": _int_attr(attrs, "rowspan"),
                    "colspan": _int_attr(attrs, "colspan"),
                }
            )

        rows.append(cells)

    return {
        "table_id": f"table_{table_index:03d}",
        "representation": "html",
        "html": table_html,
        "rows": rows,
    }


def table_plain_text(
    table_item: dict[str, Any],
) -> str:
    lines: list[str] = []

    for row in table_item.get("rows", []):
        values = [
            str(cell.get("text", "")).strip()
            for cell in row
            if str(cell.get("text", "")).strip()
        ]
        if values:
            lines.append("\t".join(values))

    return "\n".join(lines)


def extract_tables(
    markdown_text: str,
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []

    for i, match in enumerate(
        TABLE_RE.finditer(markdown_text),
        start=1,
    ):
        result.append(
            parse_html_table(
                match.group(0),
                i,
            )
        )

    return result


def extract_formulas(
    markdown_text: str,
) -> list[dict[str, Any]]:
    formulas: list[dict[str, Any]] = []
    block_spans: list[tuple[int, int]] = []

    for i, match in enumerate(
        BLOCK_FORMULA_RE.finditer(markdown_text),
        start=1,
    ):
        latex_value = match.group(1).strip()
        formulas.append(
            {
                "formula_id": f"formula_block_{i:03d}",
                "kind": "block",
                "latex": latex_value,
            }
        )
        block_spans.append(match.span())

    # 避免把 $$...$$ 中的内容再次计作 $...$ 内联公式。
    masked = list(markdown_text)
    for start, end in block_spans:
        for idx in range(start, end):
            masked[idx] = " "
    inline_source = "".join(masked)

    inline_count = 0
    for match in INLINE_FORMULA_RE.finditer(inline_source):
        latex_value = match.group(1).strip()
        if not latex_value:
            continue

        inline_count += 1
        formulas.append(
            {
                "formula_id": (
                    f"formula_inline_{inline_count:03d}"
                ),
                "kind": "inline",
                "latex": latex_value,
            }
        )

    return formulas


def markdown_to_plain_text(
    markdown_text: str,
    tables: list[dict[str, Any]],
) -> str:
    text = markdown_text.replace("\r\n", "\n").replace("\r", "\n")

    # 仅将服务商明确输出的表格标记转换为确定的行和单元格文本。
    # 表格内容和布局沿用现有标记。
    table_iter = iter(tables)

    def repl_table(_: re.Match[str]) -> str:
        item = next(table_iter)
        return "\n" + table_plain_text(item) + "\n"

    text = TABLE_RE.sub(repl_table, text)

    # 图像只保留替代文本。替代文本为空时不输出文本。
    text = IMAGE_RE.sub(
        lambda m: m.group(1).strip(),
        text,
    )

    # 链接只保留可见标签。
    text = LINK_RE.sub(
        lambda m: m.group(1),
        text,
    )

    # 公式分隔符属于标记语法，公式正文由服务商提供。
    text = BLOCK_FORMULA_RE.sub(
        lambda m: "\n" + m.group(1).strip() + "\n",
        text,
    )
    text = INLINE_FORMULA_RE.sub(
        lambda m: m.group(1).strip(),
        text,
    )

    # 按确定规则去除其余通用 HTML 标签。
    text = strip_html(text)

    # 仅清除常见的 Markdown 呈现标记。
    text = re.sub(
        r"(?m)^\s{0,3}#{1,6}\s+",
        "",
        text,
    )
    text = re.sub(
        r"(?m)^\s*>\s?",
        "",
        text,
    )
    text = re.sub(
        r"(?m)^\s*[-*+]\s+",
        "",
        text,
    )

    text = text.replace("**", "")
    text = text.replace("__", "")
    text = text.replace("~~", "")
    text = text.replace("`", "")

    # 此处只规范化影响呈现的空白。
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n[ \t]+", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)

    return html.unescape(text).strip()


def _plain_blocks_from_segment(
    segment: str,
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []

    for raw_block in re.split(r"\n\s*\n", segment):
        block = raw_block.strip()
        if not block:
            continue

        heading = re.match(
            r"^\s{0,3}(#{1,6})\s+(.*)$",
            block,
            flags=re.DOTALL,
        )

        if heading:
            level = len(heading.group(1))
            block_text = markdown_to_plain_text(
                heading.group(2),
                [],
            )
            result.append(
                {
                    "kind": "heading",
                    "level": level,
                    "text": block_text,
                }
            )
        else:
            block_text = markdown_to_plain_text(
                block,
                [],
            )
            if block_text:
                result.append(
                    {
                        "kind": "paragraph",
                        "text": block_text,
                    }
                )

    return result


SPECIAL_BLOCK_RE = re.compile(
    r"(<table\b[^>]*>.*?</table>"
    r"|\$\$.*?\$\$"
    r"|!\[[^\]]*\]\([^)]*\))",
    flags=re.IGNORECASE | re.DOTALL,
)


def extract_reading_blocks(
    markdown_text: str,
) -> list[dict[str, Any]]:
    """
    按确定规则切分服务商明确输出的 Markdown 或 HTML 块。
    沿用原有块顺序，不推断其语义阅读顺序。
    """
    result: list[dict[str, Any]] = []
    cursor = 0
    table_index = 0
    formula_index = 0
    image_index = 0

    for match in SPECIAL_BLOCK_RE.finditer(markdown_text):
        before = markdown_text[cursor:match.start()]
        result.extend(_plain_blocks_from_segment(before))

        token = match.group(0)

        if token.lower().startswith("<table"):
            table_index += 1
            table_item = parse_html_table(
                token,
                table_index,
            )
            result.append(
                {
                    "kind": "table",
                    "table_id": table_item["table_id"],
                    "text": table_plain_text(table_item),
                }
            )

        elif token.startswith("$$"):
            formula_index += 1
            formula_body = token[2:-2].strip()
            result.append(
                {
                    "kind": "formula",
                    "formula_id": (
                        f"formula_block_{formula_index:03d}"
                    ),
                    "text": formula_body,
                }
            )

        elif token.startswith("!["):
            image_index += 1
            m = IMAGE_RE.fullmatch(token)
            alt_text = ""
            path = ""
            if m:
                alt_text = m.group(1).strip()
                path = m.group(2).strip()

            result.append(
                {
                    "kind": "image",
                    "image_id": f"image_{image_index:03d}",
                    "text": alt_text,
                    "path": path,
                }
            )

        cursor = match.end()

    result.extend(
        _plain_blocks_from_segment(
            markdown_text[cursor:]
        )
    )

    for order, block in enumerate(result):
        block["block_id"] = f"block_{order + 1:03d}"
        block["order"] = order

    return result
