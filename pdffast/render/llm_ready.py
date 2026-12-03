"""PDFFast 面向 LLM 的 Markdown 渲染接口。"""

from .document import build_rendered_document, validate_canonical

__all__ = ["build_rendered_document", "validate_canonical"]
