"""面向 LLM 的文档渲染接口。"""

from .llm_ready import build_rendered_document, validate_canonical

__all__ = ["build_rendered_document", "validate_canonical"]
