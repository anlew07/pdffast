"""规范文档中的正文、表格、标题与边界标记格式。"""

from __future__ import annotations

import re
from typing import Any

from pdffast.canonical.records import record_pages


def nonempty_text_channel(content: dict[str, Any] | None) -> str:
    if not isinstance(content, dict):
        return ""
    text = content.get("text")
    if not isinstance(text, dict):
        return ""
    if str(text.get("availability") or "") != "AVAILABLE":
        return ""
    return str(text.get("content") or "").strip()


def raw_or_content(content: dict[str, Any] | None) -> str:
    if not isinstance(content, dict):
        return ""
    text = content.get("text")
    if not isinstance(text, dict):
        return ""
    raw = str(text.get("raw_content") or "").strip()
    if raw:
        return raw
    return str(text.get("content") or "").strip()


def record_page(record: dict[str, Any]) -> int | None:
    pages = record_pages(record)
    return pages[0] if pages else None


def first_page_comment(record: dict[str, Any]) -> str:
    pages = record_pages(record)
    if not pages:
        return ""
    if len(pages) == 1:
        return f"<!-- source-page: {pages[0]} -->"
    return f"<!-- source-pages: {pages[0]}-{pages[-1]} -->"


_CHAPTER_NUMBER = re.compile(r"^(?:第([一二三四五六七八九十百零〇0-9]+)章|([一二三四五六七八九十百零〇0-9]+)\s*[、.．])\s*")


def _heading_parts(text: str) -> tuple[str, str]:
    title = re.sub(r"^#+\s*", "", text.strip())
    number = _CHAPTER_NUMBER.match(title)
    chapter = ""
    if number:
        chapter = number.group(1) or number.group(2)
        title = title[number.end():]
    return chapter, re.sub(r"[\s:：、，,。；;（）()\-—_]+", "", title)


def heading_equivalent(text: str, section_title: str) -> bool:
    t = str(text or "").strip()
    if not t or "\n" in t or len(t) > 40:
        return False
    left = _heading_parts(t)
    return bool(left[1] and left == _heading_parts(section_title))


def clean_markdown_text(text: str) -> str:
    # 渲染阶段保留正文内容，
    # 只统一换行、清理行末空格并折叠过多的空行。
    text = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [ln.rstrip() for ln in text.split("\n")]
    out: list[str] = []
    blank = 0
    for ln in lines:
        if not ln.strip():
            blank += 1
            if blank <= 1:
                out.append("")
        else:
            blank = 0
            out.append(ln)
    return "\n".join(out).strip()


def append_block(chunks: list[str], block: str) -> None:
    block = str(block or "").strip()
    if not block:
        return
    if chunks and chunks[-1] != "":
        chunks.append("")
    chunks.append(block)
    chunks.append("")


def render_document_unit_boundary(unit: dict[str, Any]) -> str:
    """将已接纳的文档锚点呈现为元数据，不生成章节标题。"""
    anchor = unit["anchor"]
    page = int(anchor["page"])
    span = unit["page_range"]
    coverage = f"{span['start_page']}–{span['end_page']}页"
    if unit["range_status"] == "PARTIAL":
        extent = f"已确认覆盖：{coverage}；完整范围未确定"
    else:
        extent = f"当前证据确认覆盖：{coverage}（非独占）"
    lines = [
        f"<!-- pdffast-document-unit: {unit['document_id']}; anchor-page: {page} -->",
        f"【PDFFast文档边界元数据｜锚点第{page}页｜页内具体边界未确定｜{extent}】",
    ]
    lines.extend(
        f"标题原文 {index}：{part}"
        for index, part in enumerate(anchor["title_parts"], start=1)
    )
    lines.append("【PDFFast文档边界结束】")
    return "\n".join(lines)


def table_content(record: dict[str, Any]) -> str:
    display = str(record.get("table_display_text") or "").strip()
    if not display:
        display = str(record.get("table_text") or "").strip()
    if not display:
        rows = record.get("table_rows") or []
        if isinstance(rows, list):
            out: list[str] = []
            for row in rows:
                if isinstance(row, list):
                    vals = [str(x).strip() for x in row if str(x).strip()]
                    if vals:
                        out.append(" | ".join(vals))
            display = "\n".join(out)
    return clean_markdown_text(display)


def render_table(record: dict[str, Any]) -> str:
    display = table_content(record)
    if not display:
        return "【表格内容未能结构化输出】"
    return f"【表格】\n{display}"


def neutralize_nested_markdown_headings(text: str) -> str:
    """让版面解析服务商的内容易于阅读，同时避免新增文档章节标题。"""
    out: list[str] = []
    for line in str(text or "").splitlines():
        # 只有观测到的文档章节会渲染为标题。
        # 服务商输出的 Markdown 标题保留为正文。
        out.append(re.sub(r"^\s{0,3}#{1,6}\s+", "", line))
    return "\n".join(out)
